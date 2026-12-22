"""Exception text (which may quote a document) never reaches SQLite, logs
or the HTTP response: only allowlisted error codes and fixed messages."""
import io
import logging
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server

MARKER = "SECRET-MARKER-7f3a9c"


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(self.format(record))


class ErrorPrivacyTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db = os.path.join(self._dir.name, "stats.db")
        p = patch.object(server, "STATS_DB", self.db)
        p.start()
        self.addCleanup(p.stop)
        server.init_stats_db()
        # These tests cover the v1 text path; the v2 adapter has its own test.
        env = patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": "legacy"})
        env.start()
        self.addCleanup(env.stop)
        self.cap = _Capture()
        self.cap.setFormatter(logging.Formatter("%(name)s %(message)s"))
        root = logging.getLogger()
        root.addHandler(self.cap)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, self.cap)
        self.addCleanup(root.setLevel, old_level)
        self.client = TestClient(server.app)
        self.client.get("/limits")

    def assert_marker_absent(self, response_text: str):
        self.assertNotIn(MARKER, response_text)
        self.assertFalse([r for r in self.cap.records if MARKER in r], self.cap.records)
        with open(self.db, "rb") as fh:
            self.assertNotIn(MARKER.encode(), fh.read())
        row = server.get_recent_stats(1)[0]
        self.assertIn(row["error"], server.error_codes.MESSAGES)
        return row

    def _docx(self) -> bytes:
        import docx
        d = docx.Document()
        d.add_paragraph("Reactor coolant pump")
        buf = io.BytesIO()
        d.save(buf)
        return buf.getvalue()

    def test_unexpected_exception_in_file_translation(self):
        def boom(*a, **k):
            raise ValueError(f"bad node <w:t>{MARKER}</w:t>")
        with patch.object(server, "_translate_json_segments", side_effect=boom):
            resp = self.client.post(
                "/translate-file",
                files={"file": ("report.docx", self._docx(), "application/octet-stream")},
                data={"lang_from": "English", "lang_to": "Ukrainian"},
            )
        row = self.assert_marker_absent(resp.text)
        self.assertEqual(row["error"], "internal_error")
        self.assertIsNone(row["filename"])
        self.assertIn("ValueError", "\n".join(self.cap.records))

    def test_file_name_not_in_logs_or_stats(self):
        def boom(*a, **k):
            raise ValueError("x")
        with patch.object(server, "_translate_json_segments", side_effect=boom):
            resp = self.client.post(
                "/translate-file",
                files={"file": (f"{MARKER}.docx", self._docx(), "application/octet-stream")},
                data={"lang_from": "English", "lang_to": "Ukrainian"},
            )
        # The owner's own stream may echo their file name; logs and stats must not.
        self.assert_marker_absent(resp.text.replace(MARKER, ""))

    def test_exception_escaping_the_file_generator(self):
        def gen(*a, **k):
            raise KeyError(MARKER)
            yield  # pragma: no cover
        with patch.object(server, "translate_txt_bytes", gen):
            resp = self.client.post(
                "/translate-file",
                files={"file": ("a.txt", b"hello", "text/plain")},
                data={"lang_from": "English", "lang_to": "Ukrainian"},
            )
        row = self.assert_marker_absent(resp.text)
        self.assertEqual(row["error"], "internal_error")

    def test_unreadable_document(self):
        content = self._docx()
        with patch("docx.Document", side_effect=Exception(f"zip: {MARKER}")):
            resp = self.client.post(
                "/translate-file",
                files={"file": ("x.docx", content, "application/octet-stream")},
                data={"lang_from": "English", "lang_to": "Ukrainian"},
            )
        row = self.assert_marker_absent(resp.text)
        self.assertEqual(row["error"], "file_unreadable")

    def test_connection_error_text_not_leaked(self):
        """v1 text path (INTERPRES_TEXT_ENGINE=legacy)."""
        import requests
        with patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": "legacy"}), \
                patch.object(server.req_lib, "post",
                             side_effect=requests.ConnectionError(f"host {MARKER}")):
            resp = self.client.post("/translate", json={
                "text": "Hello", "lang_from": "English", "lang_to": "Ukrainian"})
        row = self.assert_marker_absent(resp.text)
        self.assertEqual(row["error"], "llm_unreachable")

    def test_v2_text_engine_error_code_is_allowlisted(self):
        with patch.dict(server.CFG, {"base_url": "http://127.0.0.1:9/v1", "retry": 1}), \
                patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": ""}):
            resp = self.client.post("/translate", json={
                "text": f"Hello {MARKER}", "lang_from": "English", "lang_to": "Ukrainian"})
        self.assertNotIn(MARKER, "".join(self.cap.records))
        self.assertEqual(server.get_recent_stats(1)[0]["error"], "engine_unavailable")

    def test_unexpected_exception_in_text_translation(self):
        with patch.object(server, "_translate_plain_text",
                          side_effect=RuntimeError(MARKER)):
            resp = self.client.post("/translate", json={
                "text": "Hello", "lang_from": "English", "lang_to": "Ukrainian"})
        row = self.assert_marker_absent(resp.text)
        self.assertEqual(row["error"], "internal_error")

    def test_unexpected_exception_in_html_translation(self):
        with patch.object(server, "_translate_plain_text",
                          side_effect=RuntimeError(MARKER)), \
             patch.object(server, "_translate_json_segments",
                          side_effect=RuntimeError(MARKER)), \
             patch.object(server, "_translate_unit_streaming",
                          side_effect=RuntimeError(MARKER)):
            resp = self.client.post("/translate-html", json={
                "html": "<p>Hello</p>", "lang_from": "English", "lang_to": "Ukrainian"})
        row = self.assert_marker_absent(resp.text)
        self.assertEqual(row["error"], "internal_error")

    def test_ollama_error_body_not_logged(self):
        class Resp:
            status_code = 500
            text = f"model crashed on input {MARKER}"
        with patch.object(server.req_lib, "post", return_value=Resp()):
            resp = self.client.post("/translate", json={
                "text": "Hello", "lang_from": "English", "lang_to": "Ukrainian"})
        row = self.assert_marker_absent(resp.text)
        self.assertEqual(row["error"], "llm_http_error")


if __name__ == "__main__":
    unittest.main()
