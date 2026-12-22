"""Limit request body size before any parsing, and keep uploads in RAM.

Starlette's multipart parser spools uploaded files larger than 1 MB to a
temporary file on disk.  Documents must never touch the disk, so the spool
threshold is raised (uploads stay in memory), and this middleware rejects
bodies larger than the allowed size before the parser reads them: by the
``Content-Length`` header up front, or while streaming for chunked bodies.

The per-request limit alone does not bound the sum of parallel uploads, so
document uploads also share one ``MemoryBudget``: their bytes are reserved
*before* the body is read and stay reserved until the response has ended,
that is while the document is received, waits, is translated and collected.
A request that does not fit is refused at once (503) instead of growing the
process.  A sender must finish the body within ``body_timeout`` seconds, so
stalled uploads cannot hold the budget.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

from starlette.formparsers import MultiPartParser

from ollama_gateway.budget import BudgetExceeded, MemoryBudget

MSG_BUSY = ("Сервер зараз обробляє багато документів, для нового файлу бракує пам'яті. "
            "Спробуйте за кілька хвилин.")
MSG_SLOW = "Файл не надійшов вчасно. Перевірте з'єднання і спробуйте ще раз."

# Uploaded files stay in SpooledTemporaryFile's in-memory buffer.
MultiPartParser.spool_max_size = sys.maxsize


class _Refused(Exception):
    """Stop reading the body: the request is answered with ``status``."""

    def __init__(self, status: int, message: str):
        super().__init__(status)
        self.status, self.message = status, message


class BodySizeLimitMiddleware:
    """Pure ASGI middleware; ``limit_for(path) -> (max_bytes, sse, message)``.

    ``budget`` is shared by the requests for which ``counted(path)`` is true."""

    def __init__(self, app, limit_for, budget: MemoryBudget | None = None,
                 counted=lambda path: False, body_timeout: float = 300.0):
        self.app = app
        self.limit_for = limit_for
        self.budget = budget
        self.counted = counted
        self.body_timeout = body_timeout

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        limit, sse, message = self.limit_for(scope["path"])
        length = None
        for name, value in scope.get("headers", ()):
            if name == b"content-length":
                # plain ASCII digits only: a sign or "_" is not a length
                length = int(value) if value.isdigit() else None
        if length is not None and length > limit:
            await self._reject(send, sse, 413, message)
            return

        lease = None
        if self.budget is not None and self.counted(scope["path"]):
            try:
                lease = self.budget.acquire(length)
            except BudgetExceeded:
                await self._reject(send, sse, 503, MSG_BUSY)
                return
        try:
            await self._run(scope, receive, send, limit, sse, message, length, lease)
        finally:
            if lease is not None:
                lease.release()

    async def _run(self, scope, receive, send, limit, sse, message, length, lease):
        received = 0
        complete = False
        refused: _Refused | None = None
        started = False
        deadline = time.monotonic() + self.body_timeout

        def refuse(status, text):
            nonlocal refused
            refused = _Refused(status, text)
            raise refused

        async def limited_receive():
            nonlocal received, complete
            if refused is not None:
                raise refused
            if complete or lease is None:
                event = await receive()
            else:
                try:
                    async with asyncio.timeout(deadline - time.monotonic()):
                        event = await receive()
                except TimeoutError:
                    refuse(408, MSG_SLOW)
            if event["type"] == "http.request":
                size = len(event.get("body", b""))
                received += size
                if received > limit:
                    refuse(413, message)
                # a declared length is already reserved; the server never
                # delivers more than that
                if lease is not None and length is None:
                    try:
                        lease.grow(size)
                    except BudgetExceeded:
                        refuse(503, MSG_BUSY)
                complete = not event.get("more_body", False)
            return event

        async def guarded_send(event):
            nonlocal started
            # The framework may turn the parse failure into its own 400:
            # drop that and answer below instead.
            if refused is not None and not started:
                return
            if event["type"] == "http.response.start":
                started = True
            await send(event)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _Refused:
            pass
        if refused is not None and not started:
            await self._reject(send, sse, refused.status, refused.message)

    @staticmethod
    async def _reject(send, sse: bool, status: int, message: str):
        if sse:
            body = (f"data: {json.dumps({'type': 'error', 'text': message})}\n\n"
                    f"data: {json.dumps({'type': 'done'})}\n\n").encode()
            ctype = b"text/event-stream; charset=utf-8"
        else:
            body = json.dumps({"error": message}).encode()
            ctype = b"application/json"
        headers = [(b"content-type", ctype),
                   (b"content-length", str(len(body)).encode()),
                   (b"connection", b"close")]
        if status == 503:
            headers.append((b"retry-after", b"60"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})
