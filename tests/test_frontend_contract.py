from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_new_conversation_requests_server_issued_session_id():
    template = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")

    assert "fetch('/api/new_session'" in template
    assert "currentSessionId = 'web_' + Date.now()" not in template


def test_stale_new_session_responses_cannot_replace_current_session():
    template = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")

    assert "let newSessionRequestGeneration = 0;" in template
    assert "const requestGeneration = ++newSessionRequestGeneration;" in template
    assert "requestGeneration !== newSessionRequestGeneration" in template
    assert "newSessionRequestGeneration++;\n            currentSessionId = sessionId;" in template
