"""Upload size limits and RAM-only handling of uploaded files."""
import json
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server


def sse_events(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


def fake_txt_translation(content, base_name, lang_from, lang_to, stop_event):
    yield ("done", f"{base_name}_uk.txt", "text/plain", b"len:%d" % len(content))


class UploadLimitTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app)
        self.client.get("/limits")
        self.cfg = patch.dict(server.CFG, {"max_upload_mb": 1, "builtin_max_upload_mb": 1})
        self.cfg.start()
        self.addCleanup(self.cfg.stop)

    def test_oversized_upload_rejected_before_parsing(self):
        called = []
        with patch.object(server, "translate_txt_bytes",
                          lambda *a, **k: called.append(1) or iter(())):
            resp = self.client.post(
                "/translate-file",
                files={"file": ("big.txt", b"x" * (2 * 1024 * 1024), "text/plain")},
                data={"lang_from": "English", "lang_to": "Ukrainian"},
            )
        self.assertEqual(resp.status_code, 413)
        events = sse_events(resp.text)
        self.assertEqual(events[0]["type"], "error")
        self.assertIn("1 MB", events[0]["text"])
        self.assertEqual(called, [])

    def test_oversized_chunked_body_rejected_while_streaming(self):
        def chunks():
            yield (b"--zzz\r\nContent-Disposition: form-data; name=\"file\"; "
                   b"filename=\"a.txt\"\r\nContent-Type: text/plain\r\n\r\n")
            for _ in range(40):
                yield b"y" * 65536  # 2.5 MB, no Content-Length
            yield b"\r\n--zzz--\r\n"

        resp = self.client.post(
            "/translate-file", content=chunks(),
            headers={"content-type": "multipart/form-data; boundary=zzz"},
        )
        self.assertEqual(resp.status_code, 413)

    def test_oversized_text_request_rejected(self):
        resp = self.client.post("/translate", content=b"{" + b" " * (3 * 1024 * 1024) + b"}",
                                headers={"content-type": "application/json"})
        self.assertEqual(resp.status_code, 413)

    def test_large_upload_stays_in_memory(self):
        """A 3 MB upload (above Starlette's default 1 MB spool threshold)
        must never create a temporary file on disk."""
        size = 3 * 1024 * 1024
        def no_disk(*a, **k):
            raise AssertionError("upload spooled to disk")
        with patch.dict(server.CFG, {"builtin_max_upload_mb": 5}), \
             patch.object(server, "translate_txt_bytes", fake_txt_translation), \
             patch.object(tempfile, "TemporaryFile", side_effect=no_disk), \
             patch.object(tempfile, "NamedTemporaryFile", side_effect=no_disk), \
             patch.object(tempfile, "mkstemp", side_effect=no_disk):
            resp = self.client.post(
                "/translate-file",
                files={"file": ("big.txt", b"z" * size, "text/plain")},
                data={"lang_from": "English", "lang_to": "Ukrainian"},
            )
        self.assertEqual(resp.status_code, 200)
        events = sse_events(resp.text)
        self.assertFalse([e for e in events if e["type"] == "error"], events)
        dl = next(e for e in events if e["type"] == "download")
        body = self.client.get(dl["url"]).content
        self.assertEqual(body, b"len:%d" % size)


if __name__ == "__main__":
    unittest.main()
