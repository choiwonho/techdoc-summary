import pytest


@pytest.fixture(autouse=True)
def no_real_claude_access(monkeypatch):
    """Keep tests offline: never pick up real Claude credentials or the Claude Code CLI."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr("techdoc_summary.claude_summarizer.find_claude_cli", lambda: None)
