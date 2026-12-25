"""Settings of two administrators, a damaged settings file, the journal and
the backup copy."""

import base64
import json
import os
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import admin_log
import settings_file
import translate_server as server
from admin_auth import LoginThrottle, hash_password, verify_password
from announcement import AnnouncementStore

PASSWORD = "admin-safety-pass"
HASH = hash_password(PASSWORD)


def basic(password=PASSWORD):
    return {"Authorization": "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()}


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "config.json")

    def test_damaged_file_gives_the_previous_version_with_the_current_password(self):
        settings_file.save(self.path, {"model": "a", "auth_pass_hash": "old"})
        settings_file.save(self.path, {"model": "b", "auth_pass_hash": "new"})
        for damage in (b'{"model": "b", "auth', b"", b"[]", b"\xff\xfe{"):
            with open(self.path, "wb") as fh:
                fh.write(damage)
            self.assertEqual(settings_file.load(self.path),
                             ({"model": "a", "auth_pass_hash": "new"}, "previous"))
            with open(self.path + ".damaged", "rb") as fh:
                self.assertEqual(fh.read(), damage)
            # written back: the next start is a usual one
            self.assertEqual(settings_file.load(self.path)[1], None)

    def test_no_previous_version(self):
        self.assertEqual(settings_file.load(self.path), ({}, None))
        with open(self.path, "w") as fh:
            fh.write("{")
        self.assertEqual(settings_file.load(self.path), ({}, "lost"))
        settings_file.save(self.path, {"model": "a"})
        with open(self.path + ".damaged") as fh:
            self.assertEqual(fh.read(), "{")
        self.assertFalse(os.path.exists(self.path + ".previous"))

    def test_failed_write_keeps_the_file_and_leaves_nothing_behind(self):
        settings_file.save(self.path, {"model": "a"})
        with patch.object(settings_file.os, "fsync", side_effect=OSError), self.assertRaises(OSError):
            settings_file.save(self.path, {"model": "b"})
        self.assertEqual(settings_file.load(self.path), ({"model": "a"}, None))
        self.assertEqual(os.listdir(self.dir.name), ["config.json"])

    def test_only_the_service_reads_the_files(self):
        for model in "ab":
            settings_file.save(self.path, {"model": model})
        with open(self.path, "w") as fh:
            fh.write("{")
        settings_file.load(self.path)
        for name in os.listdir(self.dir.name):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir.name, name)).st_mode), 0o600, name)


class PanelTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        for name, value in {
                "CONFIG_FILE": os.path.join(self.dir, "config.json"),
                "CFG": {**server.DEFAULTS, "auth_pass_hash": HASH},
                "STATS_DB": os.path.join(self.dir, "stats.db"),
                "GLOSSARY_CUSTOM": os.path.join(self.dir, "glossary.csv"),
                "ANNOUNCEMENT": AnnouncementStore(os.path.join(self.dir, "a.json")),
                "SETTINGS_PROBLEM": None, "ADMIN_ENV_PASSWORD": None,
                "_login_throttle": LoginThrottle()}.items():
            p = patch.object(server, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(server.reload_glossary)
        server.init_stats_db()
        self.client = TestClient(server.app, headers=basic())

    def change(self, base=None, **changes):
        return self.client.patch("/config", json={
            "changes": changes, "base": {n: (base or server.DEFAULTS)[n] for n in changes}})

    def journal(self):
        return self.client.get("/admin/log").json()["recent"]

    def upload(self, path, data, **form):
        return self.client.post(path, files={"file": ("f.csv", data)}, data=form)

    # ── two administrators ───────────────────────────────────────────────────
    def test_changes_of_two_administrators_are_joined(self):
        self.assertEqual(self.change(max_upload_mb=20).status_code, 200)
        answer = self.change(max_pdf_pages=7)
        self.assertEqual(answer.status_code, 200)
        self.assertEqual((server.CFG["max_upload_mb"], server.CFG["max_pdf_pages"]), (20, 7))
        self.assertEqual(answer.json()["config"]["max_upload_mb"], 20)
        self.assertNotIn("auth_pass_hash", answer.json()["config"])

    def test_the_same_setting_is_not_overwritten(self):
        self.change(max_upload_mb=20)
        answer = self.change(max_upload_mb=30, retry=5)
        self.assertEqual((answer.status_code, answer.json()["conflicts"]), (409, ["max_upload_mb"]))
        self.assertEqual((server.CFG["max_upload_mb"], server.CFG["retry"]), (20, 2))
        self.assertNotIn("auth_pass_hash", answer.text)
        self.assertEqual(self.change(answer.json()["config"], max_upload_mb=30).status_code, 200)

    def test_only_one_of_simultaneous_changes_wins(self):
        codes = []
        threads = [threading.Thread(target=lambda n=n: codes.append(self.change(max_upload_mb=n).status_code))
                   for n in range(10, 18)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(codes), [200] + [409] * 7)

    def test_wrong_changes_are_refused(self):
        for body, code in ((dict(changes={"retry": 99}, base={"retry": 2}), 422),
                           (dict(changes={"auth_pass_hash": "x"}, base={"auth_pass_hash": "y"}), 422),
                           (dict(changes={"retry": 3}, base={}), 400), (dict(changes={}, base={}), 400)):
            self.assertEqual(self.client.patch("/config", json=body).status_code, code, body)
        self.assertEqual(server.CFG["retry"], 2)
        blocked = self.client.patch("/config", json=dict(changes={"retry": 3}, base={"retry": 2}),
                                    headers={"Origin": "http://evil.example"})
        self.assertEqual(blocked.status_code, 403)

    def test_failed_save_changes_nothing(self):
        with patch.object(server, "save_config", side_effect=OSError("/secret/path")):
            answer = self.change(retry=3)
        self.assertEqual((answer.status_code, server.CFG["retry"]), (500, 2))
        self.assertNotIn("secret", answer.text)
        self.assertEqual(self.journal(), [])

    def test_password_set_on_the_server_is_not_undone_by_the_panel(self):
        self.change(retry=3)
        with patch("getpass.getpass", return_value="brand-new-password"), patch("builtins.print"):
            cfg = dict(server.CFG)
            self.assertEqual(server._set_admin_password_cli(), 0)
        server.CFG = cfg                                   # the running server knows the old one
        self.change({"retry": 3}, retry=4)
        with open(server.CONFIG_FILE, encoding="utf-8") as fh:
            self.assertTrue(verify_password("brand-new-password", json.load(fh)["auth_pass_hash"]))
        self.assertEqual(self.client.get("/config").status_code, 401)

    def test_announcement_of_another_administrator(self):
        body = {"enabled": False, "text": "a", "level": "info", "seen": None}
        first = self.client.post("/admin/announcement", json=body).json()["announcement"]
        self.assertNotIn("seen", first)
        second = self.client.post("/admin/announcement", json={**body, "text": "b"})
        self.assertEqual((second.status_code, second.json()["announcement"]["text"]), (409, "a"))
        second = self.client.post("/admin/announcement",
                                  json={**body, "text": "b", "seen": first["updated_at"]})
        self.assertEqual(second.status_code, 200)

    # ── damaged file ─────────────────────────────────────────────────────────
    def test_lost_settings_are_named(self):
        with open(server.CONFIG_FILE, "w") as fh:
            fh.write("{")
        cfg = server.load_config()
        self.assertEqual((cfg, server.SETTINGS_PROBLEM), (server.DEFAULTS, "lost"))
        with patch.object(server, "CFG", cfg):
            page = self.client.get("/admin")
        self.assertEqual(page.status_code, 503)
        self.assertIn("Файл налаштувань пошкоджено", page.text)
        self.assertIn("--set-admin-password", page.text)

    # ── journal ──────────────────────────────────────────────────────────────
    def test_journal_names_the_changes(self):
        self.change(retry=3)
        self.change(retry=2, base={"retry": 3})
        self.upload("/admin/glossary", "en,uk\nvalve-secret,клапан\n")
        self.client.post("/admin/glossary/clear")
        self.client.post("/admin/stats/clear")
        rows = self.journal()
        self.assertEqual([r["action"] for r in rows],
                         ["stats_clear", "glossary_clear", "glossary_upload", "settings", "settings"])
        self.assertEqual(rows[-1]["details"], {"changes": [{"field": "retry", "old": 2, "new": 3}]})
        self.assertEqual(rows[2]["details"], {"mode": "merge", "terms": 1})
        self.assertEqual(rows[0]["ip"], "testclient")

    def test_no_secrets_or_texts_in_the_journal(self):
        self.change(custom_prompt="private words", base_url="http://user:hunter2@host:1/v1?key=hunter2")
        self.upload("/admin/glossary", "en,uk\nprivate words,слово\n")
        self.client.post("/admin/announcement", json={"enabled": True, "text": "private words", "level": "info"})
        self.client.get("/config", headers=basic("hunter2"))
        with server._stats_conn() as conn:
            stored = str([tuple(r) for r in conn.execute("SELECT * FROM admin_log")])
        for word in ("private", "hunter2", "scrypt", PASSWORD, "f.csv"):
            self.assertNotIn(word, stored)
        self.assertIn("http://host:1/v1", stored)

    def test_failed_logins(self):
        for n in range(12):
            self.client.get("/config", headers=basic(f"wrong{n}"))
        with server._stats_conn() as conn:
            actions = [r["action"] for r in admin_log.recent(conn, 100)]
        self.assertEqual(actions, ["login_blocked"] + ["login_failed"] * 9)

    def test_repeated_credentials_do_not_lock_out(self):
        """An open page after a sign-out or a change of the password."""
        logout = {"Authorization": "Basic " + base64.b64encode(b"logout:logout").decode()}
        with patch.object(server, "check_credentials", side_effect=server.check_credentials) as check:
            for _ in range(30):
                self.assertEqual(self.client.get("/admin/status", headers=logout).status_code, 401)
                self.assertEqual(self.client.get("/config", headers=basic("old")).status_code, 401)
            self.assertEqual(check.call_count, 2)
        self.assertEqual(self.client.get("/config").status_code, 200)

    def test_different_guesses_still_lock_out(self):
        codes = [self.client.get("/config", headers=basic(f"{n // 3}")).status_code for n in range(40)]
        self.assertEqual(codes.index(429), 28)             # after the 10th different guess
        self.assertEqual(self.client.get("/config").status_code, 429)

    def test_refused_guess_works_once_it_is_the_password(self):
        self.assertEqual(self.client.get("/config", headers=basic("next-password")).status_code, 401)
        server.CFG["auth_pass_hash"] = hash_password("next-password")
        self.assertEqual(self.client.get("/config", headers=basic("next-password")).status_code, 200)

    def test_locked_page_tells_how_long(self):
        for n in range(10):
            self.client.get("/config", headers=basic(f"{n}"))
        page = self.client.get("/admin")
        self.assertEqual(page.status_code, 429)
        self.assertIn("Вхід тимчасово заблоковано", page.text)
        self.assertRegex(page.text, "через [1-6] хв")
        self.assertTrue(0 < int(page.headers["Retry-After"]) <= 301)

    def test_scripts_get_no_password_window(self):
        anyone = TestClient(server.app)
        self.assertIn("www-authenticate", anyone.get("/admin").headers)
        answer = anyone.get("/admin/status", headers={"X-Requested-With": "fetch"})
        self.assertEqual(answer.status_code, 401)
        self.assertNotIn("www-authenticate", answer.headers)

    def test_journal_is_bounded_and_logins_do_not_push_out_changes(self):
        with patch.object(admin_log, "KEEP_LOGINS", 3), patch.object(admin_log, "KEEP_CHANGES", 2):
            for action in ["settings"] * 3 + ["login_failed"] * 9:
                server._journal(action, "ip", changes=[])
        with server._stats_conn() as conn:
            conn.execute("INSERT INTO admin_log (timestamp, action, details) "
                         "VALUES ('2001-01-01T00:00:00Z', 'backup', '{}')")
            conn.commit()
        self.assertEqual([r["action"] for r in self.journal()], ["login_failed"] * 3 + ["settings"] * 2)

    def test_broken_journal_does_not_stop_the_work(self):
        with patch.object(admin_log, "add", side_effect=OSError):
            self.assertEqual(self.change(retry=3).status_code, 200)

    # ── copy ─────────────────────────────────────────────────────────────────
    def test_backup_and_restore(self):
        self.change(retry=5, custom_prompt="вказівка")
        self.upload("/admin/glossary", 'en,uk,domain,note\nvalve,клапан,nuclear,"a, ""b"""\n')
        self.client.post("/admin/announcement", json={"enabled": True, "text": "увага", "level": "warning"})
        copy = self.client.get("/admin/backup")
        for word in ("auth", "scrypt", "token", "ip"):
            self.assertNotIn(f'"{word}', copy.text)
        self.change({"retry": 5}, retry=2)
        self.client.post("/admin/glossary/clear")
        self.client.post("/admin/announcement", json={"enabled": False, "text": "", "level": "info"})

        plan = self.upload("/admin/restore", copy.content).json()
        self.assertEqual(plan, {"changes": [{"field": "retry", "old": 2, "new": 5}], "terms": 1, "current_terms": 0})
        self.assertEqual(server.CFG["retry"], 2)
        self.assertEqual(self.upload("/admin/restore", copy.content, check="false").json(), {"ok": True})
        self.assertEqual((server.CFG["retry"], server.CFG["custom_prompt"]), (5, "вказівка"))
        self.assertEqual(server.CFG["auth_pass_hash"], HASH)
        self.assertEqual([(e.en, e.note) for e in server._custom_glossary_entries()], [("valve", 'a, "b"')])
        notice = server.ANNOUNCEMENT.get()
        self.assertEqual((notice["text"], notice["enabled"]), ("увага", False))
        self.assertEqual(self.journal()[0]["action"], "restore")

    def test_address_with_a_password_is_not_in_the_copy(self):
        self.change(base_url="http://user:hunter2@host/v1")
        copy = self.client.get("/admin/backup")
        self.assertNotIn("hunter2", copy.text)
        self.assertEqual(self.upload("/admin/restore", copy.content, check="false").status_code, 200)
        self.assertIn("hunter2", server.CFG["base_url"])

    def test_wrong_copy_changes_nothing(self):
        good = self.client.get("/admin/backup").json()
        for wrong in ("x", "[]", "{}", "[" * 100000, {**good, "version": 2}, {**good, "glossary": [{"en": 1}]},
                      {**good, "glossary": [{"en": "a", "uk": ""}]},
                      {**good, "settings": {"auth_pass_hash": HASH}}, {**good, "settings": {"retry": 99}},
                      {**good, "announcement": {"level": "x", "text": ""}}, {**good, "announcement": None}):
            data = wrong if isinstance(wrong, str) else json.dumps(wrong)
            answer = self.upload("/admin/restore", data, check="false")
            self.assertEqual(answer.status_code, 400, data[:80])
        self.assertFalse(os.path.exists(server.CONFIG_FILE))

    def test_needs_the_password(self):
        anyone = TestClient(server.app)
        for method, path in (("GET", "/admin/log"), ("GET", "/admin/backup"), ("POST", "/admin/restore"),
                             ("PATCH", "/config")):
            self.assertEqual(anyone.request(method, path).status_code, 401, path)


if __name__ == "__main__":
    unittest.main()
