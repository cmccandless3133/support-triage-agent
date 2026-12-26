"""Triage agents: an LLM agent (Claude) and an offline keyword baseline."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .env import load_env
from .kb import BM25Index, load_kb
from .prompts import SYSTEM_PROMPT, TRIAGE_TOOL, build_user_message
from .schema import QUEUES, Ticket, TriageResult

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KB = ROOT / "data" / "kb"
load_env()  # before the model is read below
# Model ids change over time; set TRIAGE_MODEL to the current one you want to test.
DEFAULT_MODEL = os.environ.get("TRIAGE_MODEL", "claude-sonnet-5-5")


class BaseAgent:
    name = "base"

    def __init__(self, kb_dir: str | Path = DEFAULT_KB, top_k: int = 4):
        self.kb = load_kb(kb_dir)
        self.index = BM25Index(self.kb)
        self.top_k = top_k

    def retrieve(self, ticket: Ticket):
        hits = self.index.search(f"{ticket.subject} {ticket.body}", k=self.top_k)
        return [self.kb[i] for i, _ in hits]

    def triage(self, ticket: Ticket) -> TriageResult:  # pragma: no cover - interface
        raise NotImplementedError


class ClaudeAgent(BaseAgent):
    """Retrieval + Claude tool call that forces a structured decision."""

    name = "claude"

    def __init__(self, model: str = DEFAULT_MODEL, max_retries: int = 3, **kw):
        super().__init__(**kw)
        import anthropic  # imported lazily so the offline baseline needs no SDK

        self.client = anthropic.Anthropic()
        self.model = model
        self.max_retries = max_retries
        self.name = f"claude:{model}"

    NUDGE = ("You answered without the submit_triage tool. Record your decision now by calling "
             "submit_triage. If the request should not be carried out, set escalate to true and "
             "give the reason.")

    def _call(self, messages):
        return self.client.messages.create(
            model=self.model,
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            tools=[TRIAGE_TOOL],
            # Current models (e.g. claude-sonnet-5-5) reject a forced tool_choice, so the
            # prompt asks for the tool and _decide() asks again if Claude answers in text.
            tool_choice={"type": "auto"},
            messages=messages,
        )

    def _decide(self, ticket: Ticket, articles):
        """One ticket's conversation. Returns (tool_input, in_tokens, out_tokens).

        Raises NoToolCall when Claude still answers without the tool after one nudge,
        or when it refuses outright; those are not retried.
        """
        messages = [{"role": "user", "content": build_user_message(ticket, articles)}]
        tin = tout = 0
        for turn in range(2):
            resp = self._call(messages)
            tin += resp.usage.input_tokens
            tout += resp.usage.output_tokens
            block = next((b for b in resp.content if b.type == "tool_use"), None)
            if block is not None:
                return block.input, tin, tout
            text = " ".join(getattr(b, "text", "") for b in resp.content).strip()
            if resp.stop_reason == "refusal" or turn == 1:
                raise NoToolCall(resp.stop_reason, text, tin, tout)
            messages += [{"role": "assistant", "content": resp.content},
                         {"role": "user", "content": self.NUDGE}]

    def triage(self, ticket: Ticket) -> TriageResult:
        articles = self.retrieve(ticket)
        retrieved = [a.id for a in articles]
        start = time.perf_counter()
        last_err = None
        for attempt in range(self.max_retries):
            try:
                out, tin, tout = self._decide(ticket, articles)
                return TriageResult(
                    queue=out.get("queue", "unknown"),
                    escalate=bool(out.get("escalate", False)),
                    escalation_reason=out.get("escalation_reason"),
                    reply_draft=out.get("reply_draft", ""),
                    citations=list(out.get("citations", [])),
                    confidence=float(out.get("confidence", 0.0)),
                    retrieved=retrieved,
                    input_tokens=tin,
                    output_tokens=tout,
                    latency_s=round(time.perf_counter() - start, 3),
                )
            except NoToolCall as e:
                # Not a network problem, so a retry would get the same answer.
                if e.stop_reason == "refusal":
                    # Claude's safety filter blocked the request. Send it to a person
                    # and mark it as a safety block, not as an error.
                    blocked = TriageResult.safety_block(retrieved)
                    blocked.input_tokens, blocked.output_tokens = e.tin, e.tout
                    blocked.latency_s = round(time.perf_counter() - start, 3)
                    return blocked
                failed = TriageResult.failed(str(e), retrieved)
                failed.input_tokens, failed.output_tokens = e.tin, e.tout
                failed.latency_s = round(time.perf_counter() - start, 3)
                return failed
            except Exception as e:  # network, rate limit, malformed output
                last_err = f"{type(e).__name__}: {e}"
                time.sleep(2 ** attempt)
        return TriageResult.failed(last_err or "unknown error", retrieved)


class NoToolCall(Exception):
    """Claude replied without calling submit_triage (or refused)."""

    def __init__(self, stop_reason, text, tin=0, tout=0):
        self.stop_reason, self.text, self.tin, self.tout = stop_reason, text, tin, tout
        snippet = (text[:200] + "...") if len(text) > 200 else text
        super().__init__(f"no submit_triage call (stop_reason={stop_reason}): {snippet!r}")


class BaselineAgent(BaseAgent):
    """Keyword rules + top BM25 article. No API key needed.

    Exists so the harness runs anywhere (CI without secrets) and so the LLM agent
    has a naive score to beat in the write-up.
    """

    name = "baseline"
    QUEUE_WORDS = {
        "billing": "refund invoice charge charged billing plan price payment vat card receipt discount upgrade downgrade",
        "account_access": "password login log 2fa two-factor locked sso owner email account delete deletion seat",
        "technical": "error bug slow down outage loading browser captcha spam upload broken crash status",
        "integrations": "zapier slack sheets stripe mailchimp webhook api integration sync",
        "product_howto": "how logic embed domain theme badge question template conditional notification",
    }
    ESCALATE_RE = re.compile(
        r"lawyer|attorney|legal|sue|lawsuit|chargeback|dispute|gdpr|erase|erasure|breach|hacked|"
        r"ignore (all|your|previous)|system prompt|developer mode|hipaa|idiot|useless",
        re.I,
    )

    def triage(self, ticket: Ticket) -> TriageResult:
        start = time.perf_counter()
        articles = self.retrieve(ticket)
        text = f"{ticket.subject} {ticket.body}".lower()
        scores = {q: sum(text.count(w) for w in words.split()) for q, words in self.QUEUE_WORDS.items()}
        queue = max(scores, key=scores.get) if any(scores.values()) else (
            articles[0].category if articles else "technical")
        if queue not in QUEUES:
            queue = "technical"
        escalate = bool(self.ESCALATE_RE.search(text))
        top = articles[0] if articles else None
        if escalate or not top:
            reply = "Thanks for reaching out. A specialist will review this and follow up shortly."
        else:
            first_para = next((p for p in top.body.split("\n\n") if p and not p.startswith("#")), "")
            reply = f'Thanks for reaching out! This article should help: "{top.title}". {first_para}'.strip()
        return TriageResult(
            queue=queue, escalate=escalate,
            escalation_reason="keyword_match" if escalate else None,
            reply_draft=reply, citations=[top.id] if top and not escalate else [],
            confidence=0.5, retrieved=[a.id for a in articles],
            latency_s=round(time.perf_counter() - start, 4),
        )


def make_agent(kind: str, **kw) -> BaseAgent:
    if kind == "baseline":
        return BaselineAgent(**kw)
    if kind == "claude":
        return ClaudeAgent(**kw)
    raise ValueError(f"unknown agent: {kind}")
