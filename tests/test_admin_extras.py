import datetime
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import translate_server as server


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self._patch = patch.object(server, "STATS_DB", os.path.join(self._dir.name, "s.db"))
        self._patch.start()
        server.init_stats_db()

    def tearDown(self):
        self._patch.stop()
        self._dir.cleanup()

    def _insert(self, when: datetime.datetime, ip: str):
        with sqlite3.connect(server.STATS_DB) as conn:
            conn.execute("INSERT INTO stats (timestamp, ip, kind, status) VALUES (?, ?, 'text', 'success')",
                         (when.isoformat(timespec="seconds"), ip))

    def test_old_rows_with_ips_are_purged(self):
        now = datetime.datetime.now()
        self._insert(now - datetime.timedelta(days=40), "10.0.0.1")
        self._insert(now - datetime.timedelta(days=1), "10.0.0.2")
        self.assertEqual(server.purge_old_stats(30), 1)
        ips = [r["ip"] for r in server.get_recent_stats(10)]
        self.assertEqual(ips, ["10.0.0.2"])

    def test_zero_disables_purge(self):
        self._insert(datetime.datetime.now() - datetime.timedelta(days=400), "10.0.0.1")
        self.assertEqual(server.purge_old_stats(0), 0)


class OllamaGpuTests(unittest.TestCase):
    def test_remote_vram_from_api_ps(self):
        resp = Mock()
        resp.raise_for_status = Mock()
        resp.json.return_value = {"models": [
            {"name": "rinex20/translategemma3:12b", "size_vram": 8 * 1048576 * 1024},
        ]}
        with patch.object(server, "_local_gpu_status",
                          return_value={"available": False, "gpus": [], "error": "no nvidia-smi"}), \
             patch.object(server.req_lib, "get", return_value=resp) as get:
            status = server._gpu_status()
        self.assertTrue(get.call_args[0][0].endswith("/api/ps"))
        self.assertEqual(status["source"], "ollama")
        self.assertEqual(status["gpus"][0]["memory_used_mib"], 8192)
        self.assertIsNone(status["gpus"][0]["utilization_percent"])
        self.assertEqual(status["models"][0]["name"], "rinex20/translategemma3:12b")

    def test_local_wins_when_available(self):
        local = {"available": True, "gpus": [{"index": 0}], "error": None}
        with patch.object(server, "_local_gpu_status", return_value=local), \
             patch.object(server.req_lib, "get") as get:
            self.assertEqual(server._gpu_status()["source"], "nvidia-smi")
            get.assert_not_called()

    def test_both_unavailable(self):
        with patch.object(server, "_local_gpu_status",
                          return_value={"available": False, "gpus": [], "error": "a"}), \
             patch.object(server.req_lib, "get", side_effect=OSError("down")):
            status = server._gpu_status()
        self.assertFalse(status["available"])
        self.assertIn("down", status["error"])


class LogoutTests(unittest.TestCase):
    def test_logout_is_401_without_prompt_and_not_throttled(self):
        throttle = server.LoginThrottle(max_failures=2)
        with patch.object(server, "_login_throttle", throttle):
            client = TestClient(server.app)
            for _ in range(5):
                resp = client.get("/admin/logout")
                self.assertEqual(resp.status_code, 401)
                self.assertNotIn("www-authenticate", {k.lower() for k in resp.headers})
            self.assertEqual(throttle.retry_after("testclient"), 0)

    def test_admin_page_has_logout_button(self):
        self.assertIn('id="logout"', server.admin().body.decode())


if __name__ == "__main__":
    unittest.main()
