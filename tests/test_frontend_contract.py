from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_new_conversation_requests_server_issued_session_id():
    template = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")

    assert "fetch('/api/new_session'" in template
    assert "currentSessionId = 'web_' + Date.now()" not in template
