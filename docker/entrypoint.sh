#!/bin/sh
set -eu

python - <<'PY'
import os
import time
import urllib.request

url = f"http://{os.environ.get('CHROMA_HOST', 'chroma')}:{os.environ.get('CHROMA_PORT', '8000')}/api/v2/heartbeat"
deadline = time.monotonic() + 90
while True:
    try:
        urllib.request.urlopen(url, timeout=3).read()
        break
    except Exception:
        if time.monotonic() >= deadline:
            raise SystemExit("Chroma did not become ready within 90 seconds")
        time.sleep(1)
PY

python scripts/index_knowledge.py
exec python web_app.py
