import base64
import datetime
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

import translate_server as server
from admin_auth import LoginThrottle, hash_password
from announcement import AnnouncementStore, AnnouncementUpdate

NOW = datetime.datetime(2026, 12, 17, 12, 0, 0)


def upd(**kw):
    values = {"enabled": True, "text": "Оновлення о 13:00", "level": "info",
              "dismissible": True, "starts_at": None, "ends_at": None}
    values.update(kw)
    return AnnouncementUpdate(**values)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._dir.name, "a.json")
        self.store = AnnouncementStore(self.path)

    def tearDown(self):
        self._dir.cleanup()

    def test_disabled_by_default(self):
        self.assertEqual(self.store.public(NOW), {"active": False})

    def test_enable_and_persist(self):
        self.store.update(upd(), now=NOW)
        pub = AnnouncementStore(self.path).public(NOW)
        self.assertTrue(pub["active"])
        self.assertEqual(pub["text"], "Оновлення о 13:00")
        self.assertNotIn("starts_at", pub)

    def test_toggle_off(self):
        self.store.update(upd(), now=NOW)
        self.store.update(upd(enabled=False), now=NOW)
        self.assertFalse(self.store.public(NOW)["active"])

    def test_time_window(self):
        self.store.update(upd(starts_at="2026-12-17T13:00", ends_at="2026-12-17T14:00"), now=NOW)
        self.assertFalse(self.store.public(NOW)["active"])
        self.assertTrue(self.store.public(NOW.replace(hour=13, minute=30))["active"])
        self.assertFalse(self.store.public(NOW.replace(hour=14))["active"])

    def test_time_zone_aware_window(self):
        # 11:00Z..12:00Z is 13:00..14:00 in Kyiv (UTC+2).
        self.store.update(upd(starts_at="2026-12-17T11:00:00.000Z",
                              ends_at="2026-12-17T12:00:00.000Z"))
        utc = datetime.timezone.utc
        self.assertFalse(self.store.public(datetime.datetime(2026, 12, 17, 10, 59, tzinfo=utc))["active"])
        self.assertTrue(self.store.public(datetime.datetime(2026, 12, 17, 11, 30, tzinfo=utc))["active"])
        kyiv = datetime.timezone(datetime.timedelta(hours=2))
        self.assertTrue(self.store.public(datetime.datetime(2026, 12, 17, 13, 30, tzinfo=kyiv))["active"])
        self.assertFalse(self.store.public(datetime.datetime(2026, 12, 17, 14, 0, tzinfo=kyiv))["active"])

    def test_end_before_start_rejected(self):
        with self.assertRaises(ValueError):
            self.store.update(upd(starts_at="2026-12-17T14:00", ends_at="2026-12-17T13:00"))

    def test_empty_text_cannot_be_enabled(self):
        with self.assertRaises(ValueError):
            self.store.update(upd(text="   "))

    def test_critical_never_dismissible(self):
        self.store.update(upd(level="critical", dismissible=True), now=NOW)
        self.assertFalse(self.store.public(NOW)["dismissible"])

    def test_id_changes_with_text_only(self):
        self.store.update(upd(), now=NOW)
        first = self.store.public(NOW)["id"]
        self.store.update(upd(), now=NOW + datetime.timedelta(minutes=5))
        self.assertEqual(self.store.public(NOW)["id"], first)
        self.store.update(upd(text="Інший текст"), now=NOW)
        self.assertNotEqual(self.store.public(NOW)["id"], first)

    def test_validation(self):
        with self.assertRaises(ValidationError):
            upd(text="x" * 501)
        with self.assertRaises(ValidationError):
            upd(level="html")
        with self.assertRaises(ValidationError):
            upd(starts_at="not a date")
        with self.assertRaises(ValidationError):
            AnnouncementUpdate(enabled=True, text="a", level="info", extra="x")
        self.assertEqual(upd(text="a\nb\x07  c").text, "a b c")


class ApiTests(unittest.TestCase):
    PASSWORD = "announce-admin-pass"

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        cfg = {**server.DEFAULTS, "auth_pass_hash": hash_password(self.PASSWORD)}
        self._patches = [
            patch.object(server, "CFG", cfg),
            patch.object(server, "ADMIN_ENV_PASSWORD", None),
            patch.object(server, "_login_throttle", LoginThrottle()),
            patch.object(server, "ANNOUNCEMENT",
                         AnnouncementStore(os.path.join(self._dir.name, "a.json"))),
        ]
        for p in self._patches:
            p.start()
        self.client = TestClient(server.app)
        token = base64.b64encode(f"admin:{self.PASSWORD}".encode()).decode()
        self.auth = {"Authorization": f"Basic {token}"}
        self.body = {"enabled": True, "text": "<script>alert(1)</script>", "level": "warning",
                     "dismissible": True, "starts_at": None, "ends_at": None}

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._dir.cleanup()

    def test_public_endpoint_needs_no_auth(self):
        resp = self.client.get("/announcement")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"active": False})
        self.assertEqual(resp.headers["cache-control"], "no-store")

    def test_admin_endpoints_need_auth(self):
        self.assertEqual(self.client.get("/admin/announcement").status_code, 401)
        self.assertEqual(self.client.post("/admin/announcement", json=self.body).status_code, 401)

    def test_admin_sets_and_public_sees_plain_text(self):
        resp = self.client.post("/admin/announcement", json=self.body,
                                headers={**self.auth, "Origin": "http://testserver"})
        self.assertEqual(resp.status_code, 200)
        pub = self.client.get("/announcement").json()
        self.assertTrue(pub["active"])
        # Stored as plain text; the page renders it with textContent.
        self.assertEqual(pub["text"], "<script>alert(1)</script>")
        self.assertEqual(resp.headers["content-type"], "application/json")

    def test_cross_site_post_blocked(self):
        resp = self.client.post("/admin/announcement", json=self.body,
                                headers={**self.auth, "Origin": "http://evil.example"})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(self.client.get("/announcement").json()["active"])

    def test_bad_window_is_400(self):
        body = {**self.body, "starts_at": "2026-12-17T14:00", "ends_at": "2026-12-17T13:00"}
        resp = self.client.post("/admin/announcement", json=body, headers=self.auth)
        self.assertEqual(resp.status_code, 400)

    def test_pages_have_banner_and_editor(self):
        self.assertIn('id="announce"', server.USER_HTML)
        self.assertIn("textContent", server.USER_HTML)
        self.assertNotIn("announce-text').innerHTML", server.USER_HTML)
        self.assertIn('id="ann_text"', server.ADMIN_HTML)


if __name__ == "__main__":
    unittest.main()
