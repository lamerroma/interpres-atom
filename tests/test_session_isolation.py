import json
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server
from session_store import OWNER_COOKIE, ActiveJobs, ResultStore


def fake_txt_translation(content, base_name, lang_from, lang_to, stop_event):
    yield ("done", f"{base_name}_uk.txt", "text/plain", b"translated:" + content)


def sse_events(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


class SessionIsolationTests(unittest.TestCase):
    def setUp(self):
        self.alice = TestClient(server.app)
        self.bob = TestClient(server.app)
        # Each client receives its own owner cookie on first contact.
        self.alice.get("/limits")
        self.bob.get("/limits")

    def translate_file(self, client) -> dict:
        with patch.object(server, "translate_txt_bytes", fake_txt_translation):
            resp = client.post(
                "/translate-file",
                files={"file": ("secret.txt", b"hello", "text/plain")},
                data={"lang_from": "English", "lang_to": "Ukrainian"},
            )
        self.assertEqual(resp.status_code, 200)
        return next(e for e in sse_events(resp.text) if e["type"] == "download")

    def test_clients_get_distinct_httponly_owner_cookies(self):
        resp = TestClient(server.app).get("/limits")
        cookie = resp.headers["set-cookie"]
        self.assertIn(f"{OWNER_COOKIE}=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=strict", cookie)
        self.assertNotEqual(self.alice.cookies.get(OWNER_COOKIE),
                            self.bob.cookies.get(OWNER_COOKIE))

    def test_owner_can_download_own_result(self):
        evt = self.translate_file(self.alice)
        resp = self.alice.get(evt["url"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"translated:hello")
        self.assertEqual(resp.headers["cache-control"], "no-store")

    def test_other_client_cannot_download_by_known_id(self):
        evt = self.translate_file(self.alice)
        self.assertEqual(self.bob.get(evt["url"]).status_code, 404)
        anonymous = TestClient(server.app)
        self.assertEqual(anonymous.get(evt["url"]).status_code, 404)
        # Still available to the real owner.
        self.assertEqual(self.alice.get(evt["url"]).status_code, 200)

    def test_release_removes_result_and_ignores_foreign_requests(self):
        evt = self.translate_file(self.alice)
        rid = evt["result_id"]
        resp = self.bob.post("/results/release", content=json.dumps({"ids": [rid]}))
        self.assertEqual(resp.json()["released"], 0)
        resp = self.alice.post("/results/release", content=json.dumps({"ids": [rid]}))
        self.assertEqual(resp.json()["released"], 1)
        self.assertEqual(self.alice.get(evt["url"]).status_code, 404)

    def test_release_tolerates_malformed_body(self):
        resp = self.alice.post("/results/release", content=b"not json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["released"], 0)

    def test_stop_requires_job_owner(self):
        owner = self.alice.cookies.get(OWNER_COOKIE)
        request_id, event = server._active.start(owner)
        try:
            self.assertEqual(self.bob.post(f"/stop/{request_id}").status_code, 404)
            self.assertFalse(event.is_set())
            self.assertEqual(self.alice.post(f"/stop/{request_id}").status_code, 200)
            self.assertTrue(event.is_set())
        finally:
            server._active.finish(request_id)

    def test_job_is_unregistered_after_completion(self):
        before = len(server._active)
        self.translate_file(self.alice)
        self.assertEqual(len(server._active), before)


class ResultStoreTests(unittest.TestCase):
    def test_results_expire_after_ttl(self):
        now = [1000.0]
        store = ResultStore(ttl_seconds=60, clock=lambda: now[0])
        rid = store.put("owner-a", "f.txt", b"data", "text/plain")
        self.assertIsNotNone(store.get(rid, "owner-a"))
        now[0] += 61
        self.assertIsNone(store.get(rid, "owner-a"))
        self.assertEqual(len(store), 0)

    def test_purge_expired_only_drops_old_entries(self):
        now = [0.0]
        store = ResultStore(ttl_seconds=60, clock=lambda: now[0])
        old = store.put("o", "a", b"1", "x")
        now[0] = 30
        new = store.put("o", "b", b"2", "x")
        now[0] = 61
        self.assertEqual(store.purge_expired(), 1)
        self.assertIsNone(store.get(old, "o"))
        self.assertIsNotNone(store.get(new, "o"))

    def test_missing_owner_never_matches(self):
        store = ResultStore(ttl_seconds=60)
        rid = store.put("owner-a", "f", b"d", "x")
        self.assertIsNone(store.get(rid, None))
        self.assertIsNone(store.get(rid, ""))
        self.assertEqual(store.release([rid], None), 0)

    def test_active_jobs_are_thread_safe(self):
        jobs = ActiveJobs()
        ids = []

        def worker():
            for _ in range(200):
                rid, _ = jobs.start("o")
                ids.append(rid)
                jobs.finish(rid)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(jobs), 0)
        self.assertEqual(len(set(ids)), 800)


if __name__ == "__main__":
    unittest.main()
