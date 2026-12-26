import os

from triage.env import load_env


def test_env_file_fills_gaps_but_never_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIAGE_TEST_SET", "from-shell")
    monkeypatch.setenv("TRIAGE_TEST_NEW", "x")  # registers cleanup
    monkeypatch.delenv("TRIAGE_TEST_NEW")
    env = tmp_path / ".env"
    env.write_text('# comment\n\nTRIAGE_TEST_SET=from-file\nTRIAGE_TEST_NEW="abc=123"\n', encoding="utf-8")
    load_env(env)
    assert os.environ["TRIAGE_TEST_SET"] == "from-shell"
    assert os.environ["TRIAGE_TEST_NEW"] == "abc=123"


def test_missing_env_file_is_fine(tmp_path):
    load_env(tmp_path / "nope")
