"""Verify DeepSeek credentials without printing secrets or provider payloads."""

from __future__ import annotations

from pathlib import Path
import sys

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from settings import Settings


def main() -> None:
    settings = Settings.from_env().validate()
    headers = {"Authorization": f"Bearer {settings.deepseek_api_key}"}
    models = requests.get(
        f"{settings.deepseek_base_url}/models", headers=headers, timeout=settings.http_timeout
    )
    models.raise_for_status()
    ids = {item["id"] for item in models.json().get("data", [])}
    if settings.deepseek_model not in ids:
        raise SystemExit("Configured DeepSeek model is not available")
    response = requests.post(
        f"{settings.deepseek_base_url}/chat/completions",
        headers={**headers, "Content-Type": "application/json"},
        json={
            "model": settings.deepseek_model,
            "messages": [
                {"role": "system", "content": "只回复 OK"},
                {"role": "user", "content": "连接测试"},
            ],
            "max_tokens": 8,
            "thinking": {"type": "disabled"},
        },
        timeout=settings.http_timeout,
    )
    response.raise_for_status()
    if not response.json().get("choices"):
        raise SystemExit("DeepSeek returned no choices")
    print(f"DeepSeek verification passed: {settings.deepseek_model}")


if __name__ == "__main__":
    main()
