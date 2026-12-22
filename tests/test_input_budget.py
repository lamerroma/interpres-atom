"""One RAM quota for all documents being received or translated."""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import request_limits
import translate_server as server
from ollama_gateway.budget import MemoryBudget

KB = 1024


class Call:
    """One ASGI request whose body and application are driven by the test."""

    def __init__(self, app, path="/up", length=None):
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent = []
        headers = [] if length is None else [(b"content-length", str(length).encode())]
        scope = {"type": "http", "method": "POST", "path": path, "headers": headers}

        async def send(event):
            self.sent.append(event)

        self.task = asyncio.create_task(app(scope, self.inbox.get, send))

    def body(self, size, more=True):
        self.inbox.put_nowait({"type": "http.request", "body": b"x" * size, "more_body": more})

    @property
    def status(self):
        return next((e["status"] for e in self.sent if "status" in e), None)

    @property
    def text(self):
        return b"".join(e.get("body", b"") for e in self.sent).decode()


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


class InputBudgetTests(unittest.IsolatedAsyncioTestCase):
    def make(self, quota=100 * KB, timeout=5.0, limit=80 * KB):
        self.budget = MemoryBudget(quota, 10)
        self.work = asyncio.Event()             # "translation" runs until set
        self.fail = False
        self.received = 0

        async def app(scope, receive, send):
            while True:
                event = await receive()
                self.received += len(event.get("body", b""))
                if event["type"] == "http.disconnect" or not event.get("more_body"):
                    break
            if self.fail:
                raise RuntimeError("engine failed")
            await self.work.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        return request_limits.BodySizeLimitMiddleware(
            app, lambda path: (limit, False, "too large"), budget=self.budget,
            counted=lambda path: path == "/up", body_timeout=timeout)

    async def test_reserved_before_reading_and_until_the_response_ends(self):
        app = self.make()
        first = Call(app, length=60 * KB)
        await settle()
        self.assertEqual(self.budget.bytes_used, 60 * KB)       # nothing received yet
        second = Call(app, length=60 * KB)
        await second.task
        self.assertEqual(second.status, 503)
        self.assertIn(b"retry-after", dict(second.sent[0]["headers"]))
        first.body(60 * KB, more=False)
        await settle()
        self.assertEqual(self.budget.bytes_used, 60 * KB)       # being translated
        self.work.set()
        await first.task
        self.assertEqual((first.status, self.budget.bytes_used, self.budget.requests),
                         (200, 0, 0))
        third = Call(app, length=60 * KB)
        third.body(60 * KB, more=False)
        await third.task
        self.assertEqual(third.status, 200)

    async def test_chunked_bodies_are_counted_chunk_by_chunk(self):
        app = self.make()
        a, b = Call(app), Call(app)
        for _ in range(4):
            a.body(15 * KB)
            b.body(15 * KB)
        await settle()
        await b.task if b.task.done() else await a.task
        refused = b if b.task.done() else a
        self.assertEqual(refused.status, 503)
        self.assertLessEqual(self.budget.bytes_used, 100 * KB)
        self.assertLessEqual(self.received, 100 * KB)
        other = a if refused is b else b
        other.body(0, more=False)
        self.work.set()
        await other.task
        self.assertEqual((other.status, self.budget.bytes_used), (200, 0))

    async def test_many_parallel_uploads_never_exceed_the_quota(self):
        app = self.make()
        calls = [Call(app, length=30 * KB) for _ in range(9)]
        await settle()
        self.assertEqual(self.budget.bytes_used, 90 * KB)
        self.work.set()
        for c in calls:
            c.body(30 * KB, more=False)
        await asyncio.gather(*(c.task for c in calls))
        self.assertEqual(sorted(c.status for c in calls), [200] * 3 + [503] * 6)
        self.assertEqual((self.budget.bytes_used, self.budget.requests), (0, 0))

    async def test_released_on_error_disconnect_and_oversize(self):
        app = self.make()
        self.fail = True
        bad = Call(app, length=10)
        bad.body(10, more=False)
        with self.assertRaises(RuntimeError):
            await bad.task
        self.assertEqual(self.budget.bytes_used, 0)
        self.fail = False
        gone = Call(app, length=50 * KB)
        gone.inbox.put_nowait({"type": "http.disconnect"})
        self.work.set()
        await gone.task
        big = Call(app)
        big.body(90 * KB)
        await big.task
        self.assertEqual(big.status, 413)
        self.assertEqual((self.budget.bytes_used, self.budget.requests), (0, 0))

    async def test_stalled_upload_is_dropped(self):
        app = self.make(timeout=0.2)
        slow = Call(app, length=60 * KB)
        slow.body(1 * KB)
        started = time.monotonic()
        await asyncio.wait_for(slow.task, 5)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((slow.status, self.budget.bytes_used), (408, 0))

    async def test_timeout_does_not_limit_the_translation(self):
        app = self.make(timeout=0.1)
        call = Call(app, length=10)
        call.body(10, more=False)
        await asyncio.sleep(0.3)
        self.assertFalse(call.task.done())
        self.work.set()
        await call.task
        self.assertEqual(call.status, 200)

    async def test_other_requests_are_not_counted(self):
        app = self.make(quota=1)
        call = Call(app, path="/translate", length=10 * KB)
        call.body(10 * KB, more=False)
        self.work.set()
        await call.task
        self.assertEqual(call.status, 200)


class ServerBudgetTests(unittest.TestCase):
    def test_upload_over_the_quota_gets_a_readable_error(self):
        client = TestClient(server.app)
        client.get("/limits")
        used = server._input_budget.acquire(server._input_budget.max_bytes - 10)
        try:
            resp = client.post("/translate-file", data={"lang_to": "Ukrainian"},
                               files={"file": ("a.txt", b"text", "text/plain")})
        finally:
            used.release()
        self.assertEqual(resp.status_code, 503)
        events = [json.loads(x[6:]) for x in resp.text.splitlines() if x.startswith("data: ")]
        self.assertEqual([e["type"] for e in events], ["error", "done"])
        self.assertIn("пам'яті", events[0]["text"])
        self.assertEqual(server._input_budget.bytes_used, 0)

    def test_file_limit_never_exceeds_the_quota(self):
        with patch.object(server, "INPUT_MAX_MB", 8), \
                patch.dict(server.CFG, {"max_upload_mb": 50}):
            self.assertEqual(TestClient(server.app).get("/limits").json()["max_upload_mb"], 8)
            self.assertIn("8 MB", server._body_limit_for("/translate-file")[2])


if __name__ == "__main__":
    unittest.main()
