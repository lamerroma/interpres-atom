"""RAM for unpacked Office files is reserved before an engine opens them, and
given back in every case.  The load on a real process is measured by
``tools/ram_load_check.py``."""
import asyncio
import io
import json
import struct
import threading
import unittest
import zipfile
from unittest.mock import patch

import anyio
from fastapi.testclient import TestClient

import ooxml_limits
import translate_server as server
from job_stream import JobStream
from ollama_gateway.budget import MemoryBudget
from tests.integration.synthetic_docs import short_docx
from tests.integration.synthetic_office import edit_package, rich_pptx, rich_xlsx

MB = 1024 * 1024


def dense_xlsx(n=600_000):
    """A file of a few KB; one of 10 KB took 336 MB in the audit of PR #17."""
    return edit_package(rich_xlsx(), lambda name, t: t.replace("</sst>", "<si/>" * n + "</sst>")
                        if name == "xl/sharedStrings.xml" else t)


def zipped(parts: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return buf.getvalue()


class InspectTests(unittest.TestCase):
    def test_ordinary_documents_need_little(self):
        for fmt, data in (("docx", short_docx()), ("xlsx", rich_xlsx()), ("pptx", rich_pptx())):
            package = ooxml_limits.inspect(data, 512 * MB)
            for docutranslate in (True, False):
                need = ooxml_limits.working_memory(package, fmt, docutranslate)
                self.assertTrue(0 < need < 32 * MB, (fmt, need / MB))

    def test_small_file_with_many_elements(self):
        data = dense_xlsx()
        self.assertLess(len(data), 40 * 1024)
        package = ooxml_limits.inspect(data, 512 * MB)
        self.assertGreater(ooxml_limits.working_memory(package, "xlsx", True), 300 * MB)

    def test_numbers_in_a_large_sheet_are_read_as_a_stream(self):
        rows = '<row><c r="A1"><v>1</v></c></row>' * 100_000
        sheet = '<worksheet xmlns="x"><sheetData>{}</sheetData></worksheet>'
        plain = ooxml_limits.inspect(
            zipped({"xl/worksheets/sheet1.xml": sheet.format(rows)}), 512 * MB)
        inline = ooxml_limits.inspect(zipped({"xl/worksheets/sheet1.xml": sheet.format(
            rows + '<row><c t="inlineStr"/></row>')}), 512 * MB)
        self.assertEqual((plain.streamed, inline.streamed), (plain.tree, 0))
        self.assertGreater(ooxml_limits.working_memory(inline, "xlsx", True),
                           10 * ooxml_limits.working_memory(plain, "xlsx", True))

    def test_limits(self):
        with self.assertRaises(ooxml_limits.TooLarge):
            ooxml_limits.inspect(zipped({"a.bin": bytes(3 * MB)}), 2 * MB)
        with self.assertRaises(ooxml_limits.TooLarge):
            ooxml_limits.inspect(zipped({f"{i}": b"" for i in range(20_001)}), 512 * MB)

    def test_directory_is_checked_before_it_is_read(self):
        data = bytearray(zipped({"a.xml": b"<a/>"}))
        struct.pack_into("<L", data, len(data) - 22 + 12, 5 * MB)
        with patch("zipfile.ZipFile", side_effect=AssertionError("opened")), \
                self.assertRaises(ooxml_limits.TooLarge):
            ooxml_limits.inspect(bytes(data), 512 * MB)

    def test_damaged_files(self):
        good = short_docx()
        middle = bytearray(good)
        middle[60:4000] = b"\xff" * 3940
        for bad in (b"", b"PK", b"text" * 100, good[:-30], good[:len(good) // 2], bytes(middle)):
            with self.assertRaises(ooxml_limits.BadPackage):
                ooxml_limits.inspect(bad, 512 * MB)


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.budget = MemoryBudget(64 * MB, 50)
        p = patch.object(server, "_parse_budget", self.budget)
        p.start()
        self.addCleanup(p.stop)
        self.client = TestClient(server.app)
        self.client.get("/limits")

    def post(self, data, name="a.xlsx"):
        resp = self.client.post("/translate-file", data={"lang_to": "Ukrainian"},
                                files={"file": (name, data)})
        events = [json.loads(x[6:]) for x in resp.text.splitlines() if x.startswith("data: ")]
        self.assertIn(events[-1]["type"], ("done", "error"))
        self.assertEqual((self.budget.bytes_used, self.budget.requests), (0, 0))
        self.assertEqual(server._input_budget.bytes_used, 0)
        self.assertEqual(len(server._active), 0)
        return resp.status_code, next((e["text"] for e in events if e["type"] == "error"), "")

    def test_document_that_never_fits(self):
        with patch.object(server, "translate_xlsx_bytes", side_effect=AssertionError("opened")):
            status, text = self.post(dense_xlsx())
        self.assertEqual(status, 413)
        self.assertIn("розпакування", text)

    def test_archive_bomb(self):
        with patch.object(server, "_MAX_UNPACKED", 4 * MB):
            self.assertEqual(self.post(zipped({"a.bin": bytes(5 * MB)}), "a.docx")[0], 413)

    def test_document_that_does_not_fit_now(self):
        used = self.budget.acquire(self.budget.max_bytes - 1000)
        try:
            resp = self.client.post("/translate-file", data={"lang_to": "Ukrainian"},
                                    files={"file": ("a.docx", short_docx())})
        finally:
            used.release()
        self.assertEqual(resp.status_code, 503)
        self.assertIn("retry-after", resp.headers)
        self.assertIn("пам'яті", resp.text)
        self.assertEqual(self.budget.bytes_used, 0)

    def test_reserved_while_the_engine_works_and_released_after(self):
        seen = []

        def engine(*a):
            seen.append(self.budget.bytes_used)
            yield ("log", "x")
            raise RuntimeError("engine failed")
        need = ooxml_limits.working_memory(
            ooxml_limits.inspect(short_docx(), 512 * MB), "docx", False)
        with patch.object(server, "translate_docx_bytes", engine):
            self.assertTrue(self.post(short_docx(), "a.docx")[1])
        self.assertEqual(seen, [need])

    def test_refused_job_releases(self):
        reply = server.StreamingResponse(iter(['data: {"type": "done"}\n\n']), status_code=429)
        with patch.object(server, "_start_job", return_value=(None, None, reply)):
            self.assertEqual(self.post(short_docx(), "a.docx")[0], 429)

    def test_damaged_file(self):
        self.assertIn("пошкоджений", self.post(b"not a zip", "a.docx")[1])


class JobStreamTests(unittest.IsolatedAsyncioTestCase):
    """The clean-up of a job runs in a worker thread, before the memory is
    given back, also when the browser has gone."""

    async def run_stream(self, *, disconnect_after=None, started=True):
        loop_thread, log = threading.current_thread(), []
        gate = asyncio.Event()

        def job():
            try:
                yield "first"
                while True:
                    yield "more"
            finally:
                log.append(("closed", threading.current_thread() is loop_thread))
        response = JobStream(job(), on_close=lambda: log.append(("released", None)))

        async def receive():
            if started:
                await gate.wait()
            return {"type": "http.disconnect"}
        sent = []

        async def send(event):
            sent.append(event)
            if not started:
                await anyio.sleep(0.05)
            if len(sent) == disconnect_after:
                gate.set()
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        await asyncio.wait_for(response(scope, receive, send), 5)
        return log

    async def test_disconnect(self):
        self.assertEqual(await self.run_stream(disconnect_after=3),
                         [("closed", False), ("released", None)])

    async def test_disconnect_before_the_first_event(self):
        """Without a start ``finally`` would never run and the job would stay
        in the list of active jobs for ever."""
        self.assertEqual(await self.run_stream(started=False),
                         [("closed", False), ("released", None)])

    async def test_cancelled_request(self):
        log, running = [], asyncio.Event()

        def job():
            try:
                while True:
                    yield "x"
            finally:
                log.append("closed")

        async def send(event):
            running.set()
            await asyncio.sleep(0.01)
        response = JobStream(job(), on_close=lambda: log.append("released"))
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        task = asyncio.create_task(response(scope, asyncio.Event().wait, send))
        await running.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(log, ["closed", "released"])


if __name__ == "__main__":
    unittest.main()
