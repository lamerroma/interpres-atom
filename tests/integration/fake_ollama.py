"""Fake Ollama server (``/api/chat``, ``/api/tags``) for local tests.

Answers in Ollama's NDJSON stream format.  It is not a translator: a JSON
batch comes back with every value wrapped as ``UK<…>``, a single segment
("Translate to X:\\n\\n<text>") as ``UK<text>``.  ``delay`` slows every
streamed token so cancellation can be observed (prompts containing
``slow_word`` always use ``slow_delay``); ``seen`` records prompts
and whether the client disconnected.

    server = FakeOllama(delay=0.05).start()
    ... base_url = server.url ...
    server.stop()

``/v1/chat/completions`` (OpenAI-compatible, for DocuTranslate) answers
like ``fake_llm_server.py`` (``[UK] `` before every JSON segment), sleeps
``doc_delay`` per call and also counts in ``active``; ``calls`` records
``(path, start, end)`` of every model call, so tests can see how text and
document calls interleaved.

Listens on 127.0.0.1 only.  Run standalone for manual UI checks:

    python tests/integration/fake_ollama.py --port 18434 --delay 0.05
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODELS = ("translategemma:12b", "rinex20/translategemma3:12b")


def fake_answer(prompt: str) -> str:
    start = prompt.rfind("\n\n{")
    if start != -1:
        try:
            data = json.loads(prompt[start + 2:])
            return json.dumps({k: f"UK<{v}>" for k, v in data.items()}, ensure_ascii=False)
        except ValueError:
            pass
    return "UK<" + prompt.rsplit("\n\n", 1)[-1] + ">"


class FakeOllama:
    def __init__(self, delay: float = 0.0, port: int = 0, answer=fake_answer,
                 slow_word: str = "SLOW", slow_delay: float = 0.1):
        self.delay = delay
        self.slow_word = slow_word
        self.slow_delay = slow_delay
        self.answer = answer
        self.prompts: list[str] = []
        self.headers: list[dict] = []   # request headers of every /api/chat call
        self.doc_delay = 0.0
        self.doc_prompts: list[str] = []
        self.doc_models: list[str] = []
        # prompt -> (answer, finish_reason); None: like fake_llm_server
        self.doc_answer = None
        self.calls: list[tuple] = []     # (path, started, ended)
        self.disconnects = 0
        self.active = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                answers = {
                    "/api/tags": {"models": [{"name": m} for m in MODELS]},
                    "/api/version": {"version": "0.0-fake"},
                    "/api/ps": {"models": [{
                        "name": MODELS[0], "size": 9 << 30, "size_vram": 8 << 30,
                        "expires_at": "2999-01-01T00:00:00Z", "context_length": 8192,
                        "details": {"quantization_level": "Q4_K_S"}}]},
                }
                if self.path not in answers:
                    self.send_error(404)
                    return
                body = json.dumps(answers[self.path]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/v1/chat/completions":
                    self._openai(req)
                    return
                if self.path != "/api/chat":
                    self.send_error(404)
                    return
                if req.get("model") not in MODELS:
                    body = b'{"error":"model not found"}'
                    self.send_response(404)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                prompt = req["messages"][-1]["content"]
                owner.prompts.append(prompt)
                owner.headers.append({k.lower(): v for k, v in self.headers.items()})
                text = owner.answer(prompt)
                if req.get("stream") is False:      # one JSON object, like Ollama
                    owner.active += 1
                    started = time.monotonic()
                    try:
                        time.sleep(owner.delay * (len(text) // 4 + 1))
                        body = json.dumps({"model": req["model"], "done": True,
                                           "done_reason": "stop",
                                           "prompt_eval_count": len(prompt) // 4,
                                           "eval_count": len(text) // 4,
                                           "message": {"role": "assistant", "content": text}},
                                          ensure_ascii=False).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        owner.disconnects += 1
                    finally:
                        owner.active -= 1
                        owner.calls.append(("/api/chat", started, time.monotonic()))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                delay = owner.slow_delay if owner.slow_word in prompt else owner.delay
                owner.active += 1
                started = time.monotonic()
                try:
                    step = 4
                    for i in range(0, len(text), step):
                        self._chunk({"model": req["model"], "done": False,
                                     "message": {"role": "assistant",
                                                 "content": text[i:i + step]}})
                        if delay:
                            time.sleep(delay)
                    self._chunk({"model": req["model"], "done": True,
                                 "done_reason": "stop", "prompt_eval_count": len(prompt) // 4,
                                 "eval_count": len(text) // 4, "message": {"content": ""}})
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    owner.disconnects += 1
                finally:
                    owner.active -= 1
                    owner.calls.append(("/api/chat", started, time.monotonic()))

            def _openai(self, req):
                from tests.integration.fake_llm_server import fake_translate
                prompt = "\n".join(
                    m.get("content", "") if isinstance(m.get("content"), str) else ""
                    for m in req.get("messages", []))
                owner.doc_prompts.append(prompt)
                owner.headers.append({k.lower(): v for k, v in self.headers.items()})
                owner.doc_models.append(req.get("model"))
                answer, finish = owner.doc_answer(prompt) if owner.doc_answer else \
                    (fake_translate(prompt), "stop")
                owner.active += 1
                started = time.monotonic()
                try:
                    time.sleep(owner.doc_delay)
                    msg = {"id": "x", "object": "chat.completion", "model": req.get("model"),
                           "choices": [{"index": 0, "finish_reason": finish,
                                        "message": {"role": "assistant", "content": answer}}],
                           "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                     "total_tokens": 2}}
                    if req.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        chunk = {"id": "x", "object": "chat.completion.chunk",
                                 "choices": [{"index": 0, "delta": {"content": answer},
                                              "finish_reason": None}]}
                        end = {"id": "x", "object": "chat.completion.chunk",
                               "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                               "usage": msg["usage"]}
                        for obj in (chunk, end):
                            self.wfile.write(b"data: " + json.dumps(obj, ensure_ascii=False)
                                             .encode() + b"\n\n")
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        self.close_connection = True
                    else:
                        body = json.dumps(msg, ensure_ascii=False).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    owner.disconnects += 1
                finally:
                    owner.active -= 1
                    owner.calls.append(("/v1/chat/completions", started, time.monotonic()))

            def _chunk(self, obj):
                data = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
                self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self) -> "FakeOllama":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18434)
    ap.add_argument("--delay", type=float, default=0.0)
    args = ap.parse_args()
    srv = FakeOllama(delay=args.delay, port=args.port).start()
    print(f"fake Ollama on {srv.url}")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.stop()
