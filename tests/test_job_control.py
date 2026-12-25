"""Running jobs for the administrator, maintenance mode, the limit per IP and
settings of their own for the built-in engine."""

import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings_file
import translate_server as server
from admin_auth import LoginThrottle
from announcement import AnnouncementStore
from session_store import ActiveJobs, JobLimitError

FILE = {"file": ("Іваненко.txt", b"text", "text/plain")}


def events(resp):
    return [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]


def errors(resp):
    return [e["text"] for e in events(resp) if e["type"] == "error"]


class ControlTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = os.path.join(folder.name, "config.json")
        for name, value in {
                "CONFIG_FILE": self.config, "CFG": dict(server.DEFAULTS), "ADMIN_ENV_PASSWORD": "control-pass",
                "STATS_DB": os.path.join(folder.name, "s.db"), "_active": ActiveJobs(3, 50),
                "GLOSSARY_CUSTOM": os.path.join(folder.name, "g.csv"),
                "ANNOUNCEMENT": AnnouncementStore(os.path.join(folder.name, "a.json")),
                "SETTINGS_PROBLEM": None, "_login_throttle": LoginThrottle()}.items():
            p = patch.object(server, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(server.reload_glossary)
        server.init_stats_db()
        self.user = TestClient(server.app)
        self.user.get("/limits")
        self.admin = TestClient(server.app)
        self.admin.auth = ("admin", "control-pass")

    def journal(self):
        return self.admin.get("/admin/log").json()["recent"]

    # ── running jobs ─────────────────────────────────────────────────────────
    def test_administrator_cancels_a_job(self):
        begun, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(content, base_name, lang_from, lang_to, stop_event):
            begun.set()
            stop_event.wait(10)
            yield ("stopped",)

        answers = []
        with patch.object(server, "translate_txt_bytes", slow):
            thread = threading.Thread(target=lambda: answers.append(
                self.user.post("/translate-file", files=FILE)))
            thread.start()
            self.assertTrue(begun.wait(10))
            listed = self.admin.get("/admin/jobs")
            job, = listed.json()["jobs"]
            self.assertEqual((job["ip"], job["kind"], job["format"], job["size_bytes"]),
                             ("testclient", "file", "txt", 4))
            self.assertNotIn("Іваненко", listed.text)
            self.assertEqual(self.user.post(f"/admin/jobs/{job['id']}/cancel").status_code, 401)
            self.assertTrue(thread.is_alive())
            self.assertEqual(self.admin.post(f"/admin/jobs/{job['id']}/cancel").json(), {"ok": True})
            thread.join(10)
        self.assertEqual(errors(answers[0]), ["Переклад скасував адміністратор."])
        self.assertEqual(events(answers[0])[-1]["type"], "done")
        self.assertEqual(self.admin.get("/admin/jobs").json(), {"jobs": []})
        self.assertEqual(self.admin.post(f"/admin/jobs/{job['id']}/cancel").status_code, 404)
        entry = self.journal()[0]
        self.assertEqual((entry["action"], entry["details"]["kind"], entry["details"]["user_ip"]),
                         ("job_cancelled", "file", "testclient"))
        self.assertEqual(server.get_recent_stats(1)[0]["status"], "stopped")

    def test_the_end_of_a_format_is_not_shown(self):
        _, job = server._active.start("o", "file", ip="x", file_ext=" Іваненко", size_bytes=1)
        self.assertEqual(self.admin.get("/admin/jobs").json()["jobs"][0]["format"], "інший")

    def test_who_cancelled(self):
        def told(by_admin, *sent):
            _, job = server._active.start("o" + str(len(server._active)))
            def stream():
                for i, kind in enumerate(sent):
                    if i == len(sent) - 1:
                        job.by_admin = by_admin
                    yield f"data: {json.dumps({'type': kind, 'text': 'x'})}\n\n"
            return [(e["type"], e["text"]) for e in
                    (json.loads(s[6:]) for s in server._with_reason(job, stream()))]
        admin = ("error", server._MSG_CANCELLED)
        self.assertEqual(told(True, "id", "done"), [("id", "x"), admin, ("done", "x")])
        self.assertEqual(told(True, "id", "error"), [("id", "x"), admin])
        self.assertEqual(told(True, "result", "done"), [("result", "x"), ("done", "x")])   # too late
        self.assertEqual(told(False, "id", "done"), [("id", "x"), ("done", "x")])

    # ── maintenance ──────────────────────────────────────────────────────────
    def test_maintenance_refuses_new_jobs_and_survives_a_restart(self):
        _, running = server._active.start("o")
        self.assertEqual(self.user.post("/admin/maintenance", json={"enabled": True}).status_code, 401)
        self.assertEqual(self.admin.post("/admin/maintenance", json={"enabled": True}).json()["maintenance"], True)
        self.admin.post("/admin/maintenance", json={"enabled": True})
        text = {"text": "a", "lang_from": "English", "lang_to": "Ukrainian"}
        with patch.dict(os.environ, {"INTERPRES_POLYGLOT": "1"}):
            for answer in (self.user.post("/translate", json=text), self.user.post("/polyglot/translate", json={**text, "model": "m"}),
                           self.user.post("/translate-html", json={"html": "a", "lang_to": "Ukrainian"}),
                           self.user.post("/translate-file", files=FILE)):
                self.assertEqual((answer.status_code, errors(answer)), (503, [server.MSG_MAINTENANCE]))
        self.assertFalse(running.is_set())
        self.assertTrue(self.user.get("/announcement").json()["maintenance"])
        self.assertTrue(server.load_config()["maintenance"])
        self.assertNotIn("maintenance", self.admin.get("/admin/backup").json()["settings"])
        self.admin.post("/admin/maintenance", json={"enabled": False})
        self.assertEqual([e["details"] for e in self.journal() if e["action"] == "maintenance"],
                         [{"enabled": False}, {"enabled": True}])
        self.assertFalse(self.user.get("/announcement").json()["maintenance"])

    # ── limit per IP ─────────────────────────────────────────────────────────
    def test_limit_per_ip(self):
        jobs = ActiveJobs(3, 50)
        first, _ = jobs.start("a", ip="1", max_per_ip=2)
        jobs.start("b", ip="1", max_per_ip=2)
        with self.assertRaises(JobLimitError):
            jobs.start("c", ip="1", max_per_ip=2)
        jobs.start("c", ip="2", max_per_ip=2)
        jobs.start("c", ip="1")                           # off
        jobs.finish(first)

    def test_limit_per_ip_is_a_setting_and_off_by_default(self):
        for owner in "abc":
            server._active.start(owner, ip="testclient")
        def done(*a):
            yield ("done", "x.txt", "text/plain", b"x")
        with patch.object(server, "translate_txt_bytes", done):
            self.assertEqual(self.user.post("/translate-file", files=FILE).status_code, 200)
            change = {"changes": {"max_jobs_per_ip": 3}, "base": {"max_jobs_per_ip": 0}}
            self.assertEqual(self.admin.patch("/config", json=change).status_code, 200)
            answer = self.user.post("/translate-file", files=FILE)
        self.assertEqual(answer.status_code, 429)
        self.assertIn("З вашої IP-адреси вже виконується перекладів: 3", errors(answer)[0])

    # ── settings for every engine ────────────────────────────────────────────
    def test_values_of_an_older_version_go_to_both_engines(self):
        settings_file.save(self.config, {"model": "m", "max_chars": 5000, "max_upload_mb": 7})
        cfg = server.load_config()
        self.assertEqual((cfg["builtin_model"], cfg["builtin_max_chars"], cfg["builtin_max_upload_mb"]), ("m", 5000, 7))
        settings_file.save(self.config, {**cfg, "builtin_max_upload_mb": 9})
        cfg = server.load_config()
        self.assertEqual((cfg["max_upload_mb"], cfg["builtin_max_upload_mb"]), (7, 9))

    def test_script_and_copy_of_an_older_version(self):
        new = ("builtin_model", "builtin_max_chars", "builtin_max_upload_mb", "max_jobs_per_ip")
        old = {n: v for n, v in server.DEFAULTS.items() if n in server.ConfigUpdate.model_fields and n not in new}
        server.CFG["max_jobs_per_ip"] = 4
        self.assertEqual(self.admin.post("/config", json={**old, "max_upload_mb": 8}).status_code, 200)
        self.assertEqual((server.CFG["builtin_max_upload_mb"], server.CFG["max_jobs_per_ip"]), (8, 4))
        copy = self.admin.get("/admin/backup").json()
        copy["settings"] = {**old, "max_chars": 6000}
        answer = self.admin.post("/admin/restore", files={"file": ("c.json", json.dumps(copy))}, data={"check": "false"})
        self.assertEqual(answer.json(), {"ok": True})
        self.assertEqual((server.CFG["builtin_max_chars"], server.CFG["builtin_max_upload_mb"], server.CFG["max_jobs_per_ip"]),
                         (6000, 50, 4))

    def test_every_engine_has_its_own_limits_and_model(self):
        server.CFG.update(max_upload_mb=3, builtin_max_upload_mb=2, max_chars=1000, builtin_max_chars=5)
        with patch.object(server, "_doc_engine_for", lambda ext: ext == "docx" or None):
            limits = self.user.get("/limits").json()
            self.assertEqual((limits["upload_mb"]["docx"], limits["upload_mb"]["pdf"], limits["max_upload_mb"]), (3, 2, 3))
        with patch.object(server, "translate_docx_bytes") as docx:
            answer = self.user.post("/translate-file", files={"file": ("a.docx", b"x" * (2 * 1024 * 1024 + 1))})
            self.assertEqual(answer.status_code, 413)
            docx.assert_not_called()
        answer = self.user.post("/translate-file", files={"file": ("a.txt", b"sixsix")})
        self.assertIn("максимум 5", errors(answer)[0])
        server.CFG.update(model="documents", builtin_model="other")
        sent = []
        with patch.object(server, "_llm_post", lambda path, job, *, payload, **k: sent.append(payload["model"]) or 1 / 0):
            self.user.post("/translate-file", files=FILE)
        self.assertEqual(set(sent), {"other"})

    def test_status(self):
        with patch.object(server.req_lib, "get", side_effect=OSError):
            status = self.admin.get("/admin/status").json()
        self.assertEqual((status["maintenance"], status["server_limits"]["jobs_per_browser"], status["oldest_job_ms"]), (False, 3, 0))
        self.assertGreater(status["server_memory"]["max_bytes"], status["server_memory"]["bytes"])


if __name__ == "__main__":
    unittest.main()
