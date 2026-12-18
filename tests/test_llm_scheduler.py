import json
import unittest.mock
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server
from llm_scheduler import KIND_FILE, KIND_TEXT, LLMScheduler, SchedulerStopped
from session_store import ActiveJobs, Job, JobLimitError


def job(owner, kind):
    return Job(f"{owner}-{kind}-{time.monotonic_ns()}", owner, kind)


class SchedulerOrderTests(unittest.TestCase):
    def grant_sequence(self, sched, waiters):
        """Queue ``waiters`` behind a blocker, release, record serve order."""
        blocker = job("blocker", KIND_FILE)
        order = []
        lock = threading.Lock()
        with sched.slot(blocker):
            threads = []
            for w in waiters:
                def run(w=w):
                    with sched.slot(w, poll=0.01):
                        with lock:
                            order.append(w)
                t = threading.Thread(target=run)
                t.start()
                threads.append(t)
                # deterministic arrival order
                while sched.stats()["waiting"] < len(threads):
                    time.sleep(0.001)
        for t in threads:
            t.join(5)
        return order

    def test_one_request_at_a_time(self):
        sched = LLMScheduler(slots=1)
        active = []
        peak = []

        def run(j):
            with sched.slot(j, poll=0.01):
                active.append(j)
                peak.append(len(active))
                time.sleep(0.01)
                active.remove(j)

        threads = [threading.Thread(target=run, args=(job(f"u{i}", KIND_TEXT),))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(max(peak), 1)

    def test_text_is_not_stuck_behind_document_chunks(self):
        sched = LLMScheduler(slots=1)
        f1, f2, f3 = job("a", KIND_FILE), job("a", KIND_FILE), job("a", KIND_FILE)
        t1 = job("b", KIND_TEXT)
        order = self.grant_sequence(sched, [f1, f2, f3, t1])
        # blocker was a file, so the waiting text goes first
        self.assertIs(order[0], t1)

    def test_kinds_alternate_when_both_wait(self):
        sched = LLMScheduler(slots=1)
        texts = [job(f"t{i}", KIND_TEXT) for i in range(3)]
        files = [job(f"f{i}", KIND_FILE) for i in range(3)]
        order = self.grant_sequence(sched, texts + files)
        kinds = [w.kind for w in order]
        self.assertEqual(kinds, [KIND_TEXT, KIND_FILE] * 3)

    def test_owners_take_turns_within_a_kind(self):
        sched = LLMScheduler(slots=1)
        a1, a2, a3 = job("alice", KIND_FILE), job("alice", KIND_FILE), job("alice", KIND_FILE)
        b1 = job("bob", KIND_FILE)
        order = self.grant_sequence(sched, [a1, a2, a3, b1])
        self.assertEqual([w.owner for w in order[:2]], ["alice", "bob"])

    def test_position_reports_queue(self):
        sched = LLMScheduler(slots=1)
        holder, waiting = job("a", KIND_TEXT), job("b", KIND_TEXT)
        with sched.slot(holder):
            ticket = sched.request(waiting)
            self.assertFalse(ticket.wait(0.01))
            self.assertEqual(sched.position(holder), 0)
            self.assertEqual(sched.position(waiting), 1)
            ticket.close()
        self.assertEqual(sched.stats(), {"slots": 1, "busy": 0, "waiting": 0})

    def test_reentry_by_same_job_does_not_deadlock(self):
        sched = LLMScheduler(slots=1)
        j = job("a", KIND_FILE)
        with sched.slot(j):
            with sched.slot(j):
                pass
            self.assertEqual(sched.stats()["busy"], 1)
        self.assertEqual(sched.stats()["busy"], 0)

    def test_stopped_job_leaves_queue(self):
        sched = LLMScheduler(slots=1)
        holder, waiter = job("a", KIND_TEXT), job("b", KIND_TEXT)
        with sched.slot(holder):
            threading.Timer(0.05, waiter.set).start()
            with self.assertRaises(SchedulerStopped):
                with sched.slot(waiter, poll=0.01):
                    pass
            self.assertEqual(sched.stats()["waiting"], 0)

    def test_closing_granted_ticket_frees_slot(self):
        sched = LLMScheduler(slots=1)
        j = job("a", KIND_TEXT)
        ticket = sched.request(j)
        self.assertTrue(ticket.wait(0))
        ticket.close()
        ticket.close()  # idempotent
        self.assertEqual(sched.stats()["busy"], 0)


class JobLimitTests(unittest.TestCase):
    def test_per_owner_limit(self):
        jobs = ActiveJobs(max_per_owner=2)
        jobs.start("a")
        jobs.start("a")
        with self.assertRaises(JobLimitError):
            jobs.start("a")
        jobs.start("b")  # other users unaffected

    def test_total_limit(self):
        jobs = ActiveJobs(max_total=2)
        jobs.start("a")
        jobs.start("b")
        with self.assertRaises(JobLimitError):
            jobs.start("c")

    def test_finished_jobs_free_the_quota(self):
        jobs = ActiveJobs(max_per_owner=1)
        rid, _ = jobs.start("a")
        jobs.finish(rid)
        jobs.start("a")


class ServerIntegrationTests(unittest.TestCase):
    def test_file_translation_llm_calls_go_through_scheduler(self):
        seen = []

        def fake_post(*args, **kwargs):
            seen.append(server._llm.stats()["busy"])
            raise server.req_lib.exceptions.ConnectionError("offline")

        stop = Job("x", "owner", KIND_FILE)
        with patch.object(server.req_lib, "post", side_effect=fake_post):
            with self.assertRaises(server.TranslationError):
                server._translate_unit("Hello world", "English", "Ukrainian", stop)
        self.assertTrue(seen)
        self.assertTrue(all(busy == 1 for busy in seen))
        self.assertEqual(server._llm.stats()["busy"], 0)

    def test_user_over_limit_gets_429(self):
        client = TestClient(server.app)
        client.get("/limits")
        owner = client.cookies.get(server.OWNER_COOKIE)
        started = []
        try:
            for _ in range(server._active.max_per_owner):
                started.append(server._active.start(owner)[0])
            resp = client.post(
                "/translate-file",
                files={"file": ("a.txt", b"hello", "text/plain")},
                data={"lang_to": "Ukrainian"},
            )
            self.assertEqual(resp.status_code, 429)
            self.assertIn("активних перекладів", json.loads(resp.text.split("data: ")[1])["text"])
        finally:
            for rid in started:
                server._active.finish(rid)


if __name__ == "__main__":
    unittest.main()


class HealthTests(unittest.TestCase):
    def test_health_is_public_and_minimal(self):
        resp = TestClient(server.app).get("/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["version"], server.APP_VERSION)
        self.assertNotIn(server.CFG["base_url"], resp.text)

    def test_deep_health_reports_llm(self):
        client = TestClient(server.app)
        with patch.object(server.req_lib, "get", return_value=unittest.mock.Mock(status_code=200)):
            self.assertEqual(client.get("/health?deep=1").json()["llm"], "ok")
        with patch.object(server.req_lib, "get", side_effect=OSError("down")):
            resp = client.get("/health?deep=1")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["status"], "degraded")
