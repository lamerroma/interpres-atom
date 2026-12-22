"""Minimal OpenAI-compatible chat server for adapter contract tests.

Lets DocuTranslate run end to end without a GPU: it finds the JSON segment
block in the prompt and answers with the same keys, every value prefixed
with ``[UK] ``.  Like the real model it writes numbers and units in the
Ukrainian way (``1234``, ``0,35``, ``12,5 МПа``), see ``localize``. Supports streaming (SSE) and non-streaming replies.
Optional ``--delay`` slows each reply so cancel can be tested.

    python tests/integration/fake_llm_server.py --port 18080 --delay 0.5

Not a translator. For local tests only; listens on 127.0.0.1.
"""

import argparse
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 1.7.6 puts the segments into <input> and an example block after them
_INPUT = re.compile(r"<input>\s*```json\s*\n(.*)\n```\s*</input>", re.DOTALL)
_BLOCK = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)
DELAY = 0.0


def localize(text: str) -> str:
    """What translategemma did to numbers in the laboratory on 2026-12-22."""
    text = re.sub(r"(?<![\w.,\-/])(\d{1,3}) (\d{3})(?![\w.,])", r"\1\2", text)
    text = re.sub(r"(?<![\w.,\-/])(\d+)\.(\d+)(?![\w\-/]|\.\d)", r"\1,\2", text)
    return re.sub(r"(?<=\d )MPa\b", "МПа", text)


def fake_translate(prompt: str) -> str:
    blocks = _INPUT.findall(prompt) or _BLOCK.findall(prompt)
    for raw in reversed(blocks):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict):
            out = {k: (f"[UK] {localize(v)}" if isinstance(v, str) else v) for k, v in data.items()}
            return "```json\n" + json.dumps(out, ensure_ascii=False) + "\n```"
    return "[UK] " + prompt[-200:]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._send_json(200, {"object": "list",
                                  "data": [{"id": "fake", "object": "model"}]})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length) or b"{}")
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send_json(404, {"error": "not found"})
            return
        prompt = "\n".join(
            m.get("content", "") if isinstance(m.get("content"), str) else
            "".join(p.get("text", "") for p in m.get("content", []) if isinstance(p, dict))
            for m in req.get("messages", []))
        answer = fake_translate(prompt)
        if DELAY:
            time.sleep(DELAY)
        usage = {"prompt_tokens": len(prompt) // 4, "completion_tokens": len(answer) // 4,
                 "total_tokens": (len(prompt) + len(answer)) // 4}
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            for i in range(0, len(answer), 64):
                chunk = {"id": "x", "object": "chat.completion.chunk", "model": "fake",
                         "choices": [{"index": 0, "delta": {"content": answer[i:i + 64]},
                                      "finish_reason": None}]}
                self.wfile.write(b"data: " + json.dumps(chunk, ensure_ascii=False).encode() + b"\n\n")
            end = {"id": "x", "object": "chat.completion.chunk", "model": "fake",
                   "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                   "usage": usage}
            self.wfile.write(b"data: " + json.dumps(end).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True
            return
        self._send_json(200, {
            "id": "x", "object": "chat.completion", "model": "fake",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": answer}}],
            "usage": usage,
        })


def main():
    global DELAY
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--delay", type=float, default=0.0)
    args = ap.parse_args()
    DELAY = args.delay
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
