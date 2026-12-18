#!/usr/bin/env python3
"""Lab check: does cancelling through the gateway really stop inference?

Runs against a real gateway and a real Ollama (GPU).  Synthetic prompt only.

1. measures a short request alone (baseline time to first token);
2. starts a long generation with a job tag, cancels it after a few tokens
   (``DELETE /gateway/v1/jobs/{job}``) and at the same moment sends the short
   request again;
3. samples GPU utilisation from ``/gateway/v1/status`` (needs nvidia-smi on
   the gateway host) during and after the cancel.

If inference really stopped, the short request's time to first token after
the cancel is close to the baseline (+ GATEWAY_ABORT_GRACE) and GPU load
drops right after the short request ends.

Usage:
  GATEWAY_URL=http://10.113.9.18:11435 GATEWAY_TOKEN=... MONITOR_TOKEN=... \
  MODEL=translategemma:12b python3 tools/gateway_cancel_check.py
"""

from __future__ import annotations

import json
import os
import threading
import time

import requests

URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:11435").rstrip("/")
TOKEN = os.environ["GATEWAY_TOKEN"]
MONITOR = os.environ.get("MONITOR_TOKEN", TOKEN)
MODEL = os.environ.get("MODEL", "translategemma:12b")
LONG = ("Translate into Ukrainian. Then write a very long, detailed technical "
        "description of a pressurised water reactor steam generator, at least "
        "2000 words.")
SHORT = "Translate into Ukrainian: The pump is stopped."


def chat(prompt, job=None, kind="text", num_predict=4096):
    cred = f"{TOKEN}:check:{job or ''}:{kind}".rstrip(":")
    started = time.monotonic()
    first = None
    tokens = 0
    with requests.post(f"{URL}/api/chat", stream=True, timeout=(10, 600),
                       headers={"Authorization": f"Bearer {cred}"},
                       json={"model": MODEL, "stream": True,
                             "messages": [{"role": "user", "content": prompt}],
                             "options": {"num_predict": num_predict}}) as r:
        for line in r.iter_lines():
            if not line:
                continue
            data = json.loads(line)
            if data.get("error"):
                return {"status": r.status_code, "error": data.get("code") or "error",
                        "tokens": tokens, "seconds": time.monotonic() - started}
            if first is None:
                first = time.monotonic() - started
            tokens += 1
            if data.get("done"):
                break
        return {"status": r.status_code, "ttft": first, "tokens": tokens,
                "seconds": time.monotonic() - started}


def gpu_util():
    try:
        st = requests.get(f"{URL}/gateway/v1/status", timeout=5,
                          headers={"Authorization": f"Bearer {MONITOR}"}).json()
        gpus = (st.get("gpu") or {}).get("gpus") or []
        return gpus[0]["utilization_percent"] if gpus else None
    except requests.RequestException:
        return None


def main():
    print("warm-up / baseline:", chat(SHORT, num_predict=64))
    base = chat(SHORT, num_predict=64)
    print("baseline short:", base)

    job = f"cancelcheck{int(time.time())}"
    box = {}
    t = threading.Thread(target=lambda: box.update(chat(LONG, job=job, kind="file")))
    t.start()
    time.sleep(5)
    print("GPU during long generation:", gpu_util())
    cancel_at = time.monotonic()
    print("cancel:", requests.delete(f"{URL}/gateway/v1/jobs/{job}", timeout=5,
                                     headers={"Authorization": f"Bearer {TOKEN}"}).json())
    short = chat(SHORT, num_predict=64)
    t.join(30)
    print("long (cancelled):", box)
    print("short right after cancel:", short,
          f"(started {time.monotonic() - cancel_at - short['seconds']:.2f}s after cancel)")
    for _ in range(5):
        time.sleep(1)
        print("GPU after:", gpu_util())
    extra = (short.get("ttft") or 0) - (base.get("ttft") or 0)
    print(f"extra time to first token after cancel: {extra:.2f}s")


if __name__ == "__main__":
    main()
