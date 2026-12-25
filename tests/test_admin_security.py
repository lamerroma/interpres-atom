import base64
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server
from admin_auth import LoginThrottle, hash_password, same_origin, verify_password


def basic(user, pwd):
    token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


class PasswordHashTests(unittest.TestCase):
    def test_hash_roundtrip(self):
        h = hash_password("correct horse battery")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertNotIn("correct", h)
        self.assertTrue(verify_password("correct horse battery", h))
        self.assertFalse(verify_password("wrong", h))
        self.assertFalse(verify_password("x", "garbage"))


class AdminAuthTests(unittest.TestCase):
    PASSWORD = "s3cret-admin-pass"

    def setUp(self):
        self.cfg = {**server.DEFAULTS, "auth_pass_hash": hash_password(self.PASSWORD)}
        self._patches = [
            patch.object(server, "CFG", self.cfg),
            patch.object(server, "ADMIN_ENV_PASSWORD", None),
            patch.object(server, "_login_throttle", LoginThrottle(max_failures=3)),
            patch.object(server, "save_config", lambda cfg: None),
        ]
        for p in self._patches:
            p.start()
        self.client = TestClient(server.app)
        self.ok = basic("admin", self.PASSWORD)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def test_admin_disabled_without_password(self):
        server.CFG.pop("auth_pass_hash")
        resp = self.client.get("/admin", headers=basic("admin", "translate"))
        self.assertEqual(resp.status_code, 503)
        self.assertIn("--set-admin-password", resp.text)

    def test_legacy_default_password_rejected(self):
        server.CFG.pop("auth_pass_hash")
        server.CFG["auth_pass"] = "translate"
        resp = self.client.get("/admin", headers=basic("admin", "translate"))
        self.assertEqual(resp.status_code, 503)

    def test_legacy_custom_plaintext_still_works(self):
        server.CFG.pop("auth_pass_hash")
        server.CFG["auth_pass"] = "my-old-password"
        self.assertEqual(
            self.client.get("/admin", headers=basic("admin", "my-old-password")).status_code, 200)

    def test_env_password_wins(self):
        with patch.object(server, "ADMIN_ENV_PASSWORD", "from-env-123"):
            self.assertEqual(
                self.client.get("/admin", headers=basic("admin", "from-env-123")).status_code, 200)
            self.assertEqual(self.client.get("/admin", headers=self.ok).status_code, 401)

    def test_hash_login(self):
        self.assertEqual(self.client.get("/admin").status_code, 401)
        self.assertEqual(self.client.get("/admin", headers=basic("admin", "nope")).status_code, 401)
        self.assertEqual(self.client.get("/admin", headers=self.ok).status_code, 200)

    def test_prefix_does_not_overmatch(self):
        # /administrator is not an admin path and must not ask for a password.
        self.assertEqual(self.client.get("/administrator").status_code, 404)

    def test_config_never_returns_secrets(self):
        server.CFG["auth_pass"] = "legacy"
        for url in ("/config", "/config/defaults"):
            data = self.client.get(url, headers=self.ok).json()
            self.assertNotIn("auth_pass", data)
            self.assertNotIn("auth_pass_hash", data)

    def test_brute_force_lockout(self):
        for n in range(3):
            self.assertEqual(
                self.client.get("/admin", headers=basic("admin", f"bad{n}")).status_code, 401)
        resp = self.client.get("/admin", headers=self.ok)
        self.assertEqual(resp.status_code, 429)
        self.assertIn("Retry-After", resp.headers)

    def test_cross_site_post_blocked(self):
        with patch.object(server, "clear_stats") as clear:
            resp = self.client.post(
                "/admin/stats/clear",
                headers={**self.ok, "Origin": "http://evil.example"},
            )
            self.assertEqual(resp.status_code, 403)
            resp = self.client.post(
                "/admin/stats/clear",
                headers={**self.ok, "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(resp.status_code, 403)
            clear.assert_not_called()

    def test_same_origin_post_allowed(self):
        with patch.object(server, "clear_stats") as clear:
            resp = self.client.post(
                "/admin/stats/clear",
                headers={**self.ok, "Origin": "http://testserver",
                         "Sec-Fetch-Site": "same-origin"},
            )
            self.assertEqual(resp.status_code, 200)
            clear.assert_called_once()

    def test_stats_limit_clamped(self):
        with patch.object(server, "get_recent_stats", return_value=[]) as recent:
            self.client.get("/admin/stats?limit=999999", headers=self.ok)
            recent.assert_called_with(1000)


class SameOriginTests(unittest.TestCase):
    def test_rules(self):
        self.assertTrue(same_origin({}, "a:1"))
        self.assertTrue(same_origin({"origin": "http://a:1"}, "a:1"))
        self.assertFalse(same_origin({"origin": "http://b:1"}, "a:1"))
        self.assertFalse(same_origin({"origin": "null"}, "a:1"))
        self.assertFalse(same_origin({"sec-fetch-site": "same-site"}, "a:1"))


class TestIsolationFromRealData(unittest.TestCase):
    def test_tests_use_temporary_stats_and_config(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(server.__file__)))
        self.assertNotEqual(os.path.dirname(server.STATS_DB), os.path.dirname(server.__file__))
        self.assertNotEqual(os.path.dirname(server.CONFIG_FILE), os.path.dirname(server.__file__))
        self.assertTrue(repo)


if __name__ == "__main__":
    unittest.main()
