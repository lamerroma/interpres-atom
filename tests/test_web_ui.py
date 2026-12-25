"""The user page: local assets only, options from the settings, and its
behaviour in a browser with answers of the server made by the test
(tests/ui/web_ui_check.cjs).  No model, no engine."""

import json
import os
import re
import subprocess
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server
from tests.gateway.servers import ServerThread
from tests.test_text_ui_browser import HERE, _playwright_available


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(server.app)

    def test_everything_comes_from_this_server(self):
        page = self.client.get("/")
        self.assertIn("connect-src 'self'", page.headers["content-security-policy"])
        self.assertNotIn("http", page.headers["content-security-policy"])
        assets = re.findall(r'(?:src|href)="(/[^"]+)"', page.text)
        self.assertTrue({"/static/app.css", "/static/app.js"} <= set(assets))
        sources = [page.text]
        for name in server._STATIC_FILES:
            answer = self.client.get(f"/static/{name}")
            self.assertEqual(answer.status_code, 200, name)
            sources.append(answer.text)
        self.assertEqual(server._STATIC_FILES | {"index.html"}, set(os.listdir(server.STATIC_DIR)))
        for source in sources:
            urls = [u for u in re.findall(r"https?://[\w.]+", source) if u != "http://www.w3.org"]
            self.assertEqual(urls, [])

    def test_other_files_are_not_served(self):
        for path in ("/static/../translate_server.py", "/static/stats.db", "/static/index.html"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_former_address_of_the_text_page(self):
        answer = self.client.get("/polyglot", follow_redirects=False)
        self.assertEqual((answer.status_code, answer.headers["location"]), (307, "/#text"))

    def test_formats_come_from_the_settings(self):
        engine = type("Adapter", (), {"cfg": type("Cfg", (), {"formats": ("docx", "xlsx")})})()
        with patch.object(server, "_DOC_ADAPTER", engine), patch.object(server, "GLOSSARY_ENABLED", True):
            limits = self.client.get("/limits").json()
            self.assertEqual(limits["formats"], ["docx", "xlsx", "pptx", "pdf", "txt"])
            self.assertEqual(limits["checked_formats"], ["docx", "xlsx"])
            self.assertEqual(limits["glossary_formats"], ["docx", "xlsx"])
            with patch.dict(os.environ, {"INTERPRES_DOCUTRANSLATE_GLOSSARY": "0"}):
                self.assertEqual(self.client.get("/limits").json()["glossary_formats"], [])
        with patch.object(server, "_DOC_ADAPTER", None), \
                patch.object(server, "_DOC_REFUSED", frozenset(("docx", "xlsx", "pptx"))):
            limits = self.client.get("/limits").json()
            self.assertEqual((limits["formats"], limits["checked_formats"]), (["pdf", "txt"], []))


@unittest.skipUnless(_playwright_available(), "node + playwright not installed")
class BrowserTests(unittest.TestCase):
    def test_page_in_a_browser(self):
        srv = ServerThread(server.app).start()
        try:
            run = subprocess.run(["node", os.path.join(HERE, "ui", "web_ui_check.cjs"), srv.url],
                                 capture_output=True, text=True, timeout=120)
        finally:
            srv.stop()
        self.assertEqual(run.returncode, 0, run.stderr[-3000:])
        results = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual({k: v for k, v in results.items() if v != "ok"}, {})
        self.assertEqual(len(results), 22)


if __name__ == "__main__":
    unittest.main()
