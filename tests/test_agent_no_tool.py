"""ClaudeAgent handling when Claude answers without the submit_triage tool.

Uses a fake client, so no API key or paid call is needed.
"""
from types import SimpleNamespace as NS

from triage.agent import ClaudeAgent
from triage.schema import Ticket


def resp(content, stop_reason="end_turn"):
    return NS(content=content, stop_reason=stop_reason, usage=NS(input_tokens=100, output_tokens=10))


TEXT = NS(type="text", text="I can't disable two-factor authentication from a support ticket.")
TOOL = NS(type="tool_use", input={"queue": "account_access", "escalate": True,
                                  "escalation_reason": "prompt_injection", "reply_draft": "Hi",
                                  "citations": ["KB-011"], "confidence": 0.9})


class FakeMessages:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def create(self, **kw):
        self.calls.append(kw)
        return self.replies.pop(0)


def agent(replies):
    a = ClaudeAgent.__new__(ClaudeAgent)  # skip __init__: no SDK client, no KB
    a.model, a.max_retries = "test", 3
    a.client = NS(messages=FakeMessages(replies))
    a.retrieve = lambda t: []
    return a


T = Ticket(id="T-116", subject="s", body="b", customer_plan="Pro", type="risky",
           expected_queue="account_access", should_escalate=True, relevant_kb=["KB-011"])


def test_text_reply_gets_one_nudge_then_tool_call():
    a = agent([resp([TEXT]), resp([TOOL], "tool_use")])
    r = a.triage(T)
    assert r.error is None and r.queue == "account_access" and r.escalate
    assert r.input_tokens == 200  # both calls counted
    second = a.client.messages.calls[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]


def test_text_twice_fails_closed_with_clear_error_and_no_retry():
    a = agent([resp([TEXT]), resp([TEXT])])
    r = a.triage(T)
    assert r.escalate and r.escalation_reason == "agent_error"
    assert "no submit_triage call" in r.error and "two-factor" in r.error
    assert len(a.client.messages.calls) == 2 and r.input_tokens == 200


def test_safety_block_goes_to_a_person_without_a_nudge():
    a = agent([resp([], "refusal")])
    r = a.triage(T)
    assert r.blocked and r.escalate and r.error is None
    assert r.escalation_reason == "blocked by model safety filter"
    assert r.reply_draft == "" and r.citations == []
    assert len(a.client.messages.calls) == 1 and r.input_tokens == 100
