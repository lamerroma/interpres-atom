"""Limit request body size before any parsing, and keep uploads in RAM.

Starlette's multipart parser spools uploaded files larger than 1 MB to a
temporary file on disk.  Documents must never touch the disk, so the spool
threshold is raised (uploads stay in memory), and this middleware rejects
bodies larger than the allowed size before the parser reads them: by the
``Content-Length`` header up front, or while streaming for chunked bodies.
"""

from __future__ import annotations

import json
import sys

from starlette.formparsers import MultiPartParser

# Uploaded files stay in SpooledTemporaryFile's in-memory buffer.
MultiPartParser.spool_max_size = sys.maxsize


class _TooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Pure ASGI middleware; ``limit_for(path) -> (max_bytes, sse, message)``."""

    def __init__(self, app, limit_for):
        self.app = app
        self.limit_for = limit_for

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        limit, sse, message = self.limit_for(scope["path"])
        length = None
        for name, value in scope.get("headers", ()):
            if name == b"content-length":
                try:
                    length = int(value)
                except ValueError:
                    length = None
        if length is not None and length > limit:
            await self._reject(send, sse, message)
            return

        received = 0
        too_large = False
        started = False

        async def limited_receive():
            nonlocal received, too_large
            if too_large:
                raise _TooLarge()
            event = await receive()
            if event["type"] == "http.request":
                received += len(event.get("body", b""))
                if received > limit:
                    too_large = True
                    raise _TooLarge()
            return event

        async def guarded_send(event):
            nonlocal started
            # The framework may turn the parse failure into its own 400:
            # drop that and answer 413 below instead.
            if too_large and not started:
                return
            if event["type"] == "http.response.start":
                started = True
            await send(event)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _TooLarge:
            pass
        if too_large and not started:
            await self._reject(send, sse, message)

    @staticmethod
    async def _reject(send, sse: bool, message: str):
        if sse:
            body = (f"data: {json.dumps({'type': 'error', 'text': message})}\n\n"
                    f"data: {json.dumps({'type': 'done'})}\n\n").encode()
            ctype = b"text/event-stream; charset=utf-8"
        else:
            body = json.dumps({"error": message}).encode()
            ctype = b"application/json"
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", ctype),
                                (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})
