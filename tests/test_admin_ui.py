"""The admin panel in a browser (tests/ui/admin_ui_check.cjs) against the real
server with settings, statistics and glossary of its own."""

import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import translate_server as server
from announcement import AnnouncementStore
from tests.gateway.servers import ServerThread
from tests.test_text_ui_browser import HERE, _playwright_available

PASSWORD = "admin-ui-test-pass"


@unittest.skipUnless(_playwright_available(), "node + playwright not installed")
class AdminBrowserTests(unittest.TestCase):
    def test_panel_in_a_browser(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(server, "CONFIG_FILE", os.path.join(folder, "config.json")), \
                patch.object(server, "CFG", dict(server.DEFAULTS)), \
                patch.object(server, "STATS_DB", os.path.join(folder, "stats.db")), \
                patch.object(server, "GLOSSARY_CUSTOM", os.path.join(folder, "glossary.csv")), \
                patch.object(server, "ANNOUNCEMENT", AnnouncementStore(os.path.join(folder, "a.json"))), \
                patch.object(server, "ADMIN_ENV_PASSWORD", PASSWORD), \
                patch.object(server, "_login_throttle", server.LoginThrottle()):
            server.init_stats_db()
            row = {"ip": "192.0.2.1", "lang_from": "English", "lang_to": "Ukrainian"}
            server.log_stat(**row, kind="polyglot", chars=1200, duration=62.0, waited_ms=2000, status="success")
            server.log_stat(**row, kind="polyglot", chars=10, duration=1.0, status="error",
                            error="model_not_found")
            server.log_stat(**row, kind="file", file_ext="xlsx", size_bytes=2048, duration=9.0, status="error",
                            error="doc_needs_review")
            srv = ServerThread(server.app).start()
            try:
                run = subprocess.run(["node", os.path.join(HERE, "ui", "admin_ui_check.cjs"),
                                      srv.url, PASSWORD], capture_output=True, text=True, timeout=120)
            finally:
                srv.stop()
        server.reload_glossary()
        self.assertEqual(run.returncode, 0, run.stderr[-3000:])
        results = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual({k: v for k, v in results.items() if v != "ok"}, {})
        self.assertEqual(len(results), 29)


if __name__ == "__main__":
    unittest.main()
