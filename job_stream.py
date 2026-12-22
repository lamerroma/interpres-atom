"""Streaming response of a translation job that always ends in order.

Starlette drops a generator when the browser disconnects and leaves the rest
to the garbage collector: its ``finally`` block, which cancels the job at the
gateway and at DocuTranslate over HTTP, then runs at an unknown moment and
possibly on the event loop, where it would stop every other request.  Here
the generator is closed in a worker thread before the response ends, and only
then ``on_close`` gives the reserved memory back.
"""

from __future__ import annotations

import ctypes
import inspect
import logging
from typing import Callable, Optional

import anyio
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

log = logging.getLogger("translator")

try:
    _malloc_trim = ctypes.CDLL(None).malloc_trim
except (AttributeError, OSError, TypeError):
    _malloc_trim = None                    # not glibc: nothing to do


def _finish(generator) -> None:
    try:
        if inspect.getgeneratorstate(generator) == inspect.GEN_CREATED:
            # gone before the first event: start it, or ``finally`` never runs
            # and the job stays registered for ever
            next(generator, None)
        generator.close()
    except Exception as e:
        log.warning("job clean-up failed: %s", type(e).__name__)


class JobStream(StreamingResponse):
    """``generator`` must register nothing after its first event."""

    def __init__(self, generator, *, on_close: Optional[Callable[[], None]] = None,
                 heavy: bool = False, **kw):
        super().__init__(generator, media_type="text/event-stream", **kw)
        self._generator = generator
        self._on_close = on_close
        self._heavy = heavy

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await run_in_threadpool(_finish, self._generator)
                    if self._heavy and _malloc_trim is not None:
                        # freed XML trees go back to the system, not to a pool
                        # that the next document in another thread cannot use
                        await run_in_threadpool(_malloc_trim, 0)
                finally:
                    if self._on_close is not None:
                        self._on_close()
