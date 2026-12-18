"""Fake Ollama for gateway tests (synthetic data only, no GPU).

Behaves like Ollama where the gateway cares:

* ``/api/chat`` / ``/api/generate`` stream NDJSON, ``/v1/chat/completions``
  streams SSE (or returns JSON with ``"stream": false``);
* the answer echoes the prompt (to detect cross-user leaks);
* a generation stops at the next token when the client connection closes —
  like Ollama — and the fake records when that happened, so tests can check
  that the next call starts only after the previous inference really ended.

Per-request knobs in ``options``: ``fake_tokens`` (default 5),
``fake_delay`` seconds per token (default 0.01), ``fake_status`` (HTTP code),
``fake_header_delay`` seconds of "prompt processing" before response headers
(the generation already counts as running and stops on disconnect).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, field


@dataclass
class Generation:
    path: str
    text: str
    started: float
    ended: float | None = None
    outcome: str = "running"     # done | disconnected


@dataclass
class FakeState:
    active: int = 0
    max_active: int = 0
    generations: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    requests: list = field(default_factory=list)   # (method, path, headers)

    def reset(self):
        with self.lock:
            self.active = self.max_active = 0
            self.generations.clear()
            self.requests.clear()


def _prompt(body: dict) -> str:
    if "messages" in body:
        msgs = body.get("messages") or [{}]
        return str(msgs[-1].get("content", ""))
    return str(body.get("prompt", ""))


class FakeOllama:
    def __init__(self):
        self.state = FakeState()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        path, method = scope["path"], scope["method"]
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        with self.state.lock:
            self.state.requests.append((method, path, headers))
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        if method == "GET" and path == "/api/version":
            return await self._json(send, 200, {"version": "0.0.0-fake"})
        if method == "GET" and path == "/api/ps":
            return await self._json(send, 200, {"models": [{
                "name": "fake:1b", "model": "fake:1b", "size": 2000,
                "size_vram": 1500, "expires_at": "2099-01-01T00:00:00Z",
                "details": {"parameter_size": "1B", "quantization_level": "Q4"}}]})
        if method == "GET" and path == "/api/tags":
            return await self._json(send, 200, {"models": [{"name": "fake:1b"},
                                                          {"name": "other:7b"}]})
        if method == "GET" and path == "/v1/models":
            return await self._json(send, 200, {"object": "list", "data": [
                {"id": "fake:1b"}, {"id": "other:7b"}]})
        if method == "POST" and path in ("/api/chat", "/api/generate",
                                         "/v1/chat/completions", "/api/embed"):
            data = json.loads(body or b"{}")
            return await self._generate(path, data, receive, send)
        return await self._json(send, 404, {"error": "not found"})

    async def _json(self, send, status, obj):
        raw = json.dumps(obj).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": raw})

    async def _generate(self, path, data, receive, send):
        opts = data.get("options") or {}
        status = int(opts.get("fake_status") or 200)
        if status != 200:
            return await self._json(send, status, {"error": "fake failure"})
        tokens = int(opts.get("fake_tokens", 5))
        delay = float(opts.get("fake_delay", 0.01))
        text = _prompt(data)
        answer = "ECHO:" + text
        # deterministic split of the answer into ``tokens`` chunks
        step = max(1, -(-len(answer) // max(1, tokens)))
        pieces = [answer[i:i + step] for i in range(0, len(answer), step)]
        pieces += [""] * max(0, tokens - len(pieces))
        gen = Generation(path, text, time.monotonic())
        with self.state.lock:
            self.state.generations.append(gen)
            self.state.active += 1
            self.state.max_active = max(self.state.max_active, self.state.active)
        disconnected = asyncio.Event()

        async def watch():
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    disconnected.set()
                    return

        watcher = asyncio.ensure_future(watch())
        openai = path.startswith("/v1/")
        stream = data.get("stream", not openai)
        header_delay = float(opts.get("fake_header_delay", 0))
        try:
            waited = 0.0
            while waited < header_delay:
                await asyncio.sleep(0.01)
                waited += 0.01
                if disconnected.is_set():
                    gen.outcome = "disconnected"
                    return
            if stream:
                ctype = b"text/event-stream" if openai else b"application/x-ndjson"
                await send({"type": "http.response.start", "status": 200,
                            "headers": [(b"content-type", ctype)]})
            for piece in pieces:
                await asyncio.sleep(delay)
                if disconnected.is_set():
                    gen.outcome = "disconnected"
                    return
                if stream:
                    await send({"type": "http.response.body", "more_body": True,
                                "body": self._chunk(openai, piece, False)})
            if disconnected.is_set():
                gen.outcome = "disconnected"
                return
            if stream:
                await send({"type": "http.response.body", "more_body": False,
                            "body": self._chunk(openai, "", True)})
            elif openai:
                await self._json(send, 200, {"choices": [
                    {"message": {"role": "assistant", "content": answer},
                     "finish_reason": "stop"}]})
            else:
                await self._json(send, 200, {"message": {"content": answer},
                                             "done": True})
            gen.outcome = "done"
        finally:
            watcher.cancel()
            gen.ended = time.monotonic()
            with self.state.lock:
                self.state.active -= 1

    @staticmethod
    def _chunk(openai: bool, piece: str, done: bool) -> bytes:
        if openai:
            if done:
                return b"data: [DONE]\n\n"
            obj = {"choices": [{"delta": {"content": piece}, "index": 0}]}
            return f"data: {json.dumps(obj)}\n\n".encode()
        obj = {"message": {"role": "assistant", "content": piece}, "done": done}
        if done:
            obj["done_reason"] = "stop"
        return (json.dumps(obj) + "\n").encode()
