import pytest


@pytest.fixture(autouse=True)
def no_real_claude_credentials(monkeypatch):
    """Keep tests offline: never pick up a developer's real Claude credentials."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
