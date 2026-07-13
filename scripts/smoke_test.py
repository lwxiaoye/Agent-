"""HTTP smoke test for the running customer-service stack."""

from __future__ import annotations

import json
import sys
import urllib.request


BASE_URL = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:5000"


def request_json(path: str, *, method: str = "GET", payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> None:
    ready = request_json("/health/ready")
    assert ready["status"] == "ok"
    session_id = request_json("/api/new_session", method="POST", payload={})["session_id"]
    for question in ("iPhone 无法充电怎么办", "拯救者无线网卡驱动怎么更新"):
        answer = request_json(
            "/api/chat", method="POST", payload={"message": question, "session_id": session_id}
        )
        assert answer["response"]
        assert answer["citations"]
        assert "[1]" in answer["response"]
    detail = request_json(f"/api/sessions/{session_id}")
    assert len(detail["session"]["conversation_history"]) == 4
    print("HTTP smoke test passed: health, iPhone, Legion, citations, persistence")


if __name__ == "__main__":
    main()
