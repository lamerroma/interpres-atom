"""No model access; test queue snapshots, ownership and progress tracking."""
import threading
import unittest

from llm_scheduler import LLMScheduler
from session_store import ActiveJobs, Job


class UserProgressTests(unittest.TestCase):
    def test_progress_counts_are_bounded(self):
        job = Job("test", "owner", "file")
        self.assertIsNone(job.progress()["eta_seconds"])
        job.begin_progress(4, "segments")
        job.advance_progress(1)
        p = job.progress()
        self.assertEqual((p["completed"], p["total"], p["pct"]), (1, 4, 25))
        self.assertIsNotNone(p["eta_seconds"])
        job.advance_progress(10)
        p = job.progress()
        self.assertEqual((p["completed"], p["pct"]), (4, 99))
        self.assertIsNone(p["eta_seconds"])

    def test_progress_is_owned_and_removed(self):
        jobs = ActiveJobs()
        jid, job = jobs.start("owner", "file")
        self.assertIs(jobs.get(jid, "owner"), job)
        self.assertIsNone(jobs.get(jid, "foreign"))
        self.assertIsNone(jobs.get(jid, None))
        jobs.finish(jid)
        self.assertIsNone(jobs.get(jid, "owner"))

    def test_queue_state_tracks_actual_scheduler(self):
        scheduler = LLMScheduler(1)
        first = Job("a", "first", "file")
        next_job = Job("b", "second", "file")
        self.assertEqual(scheduler.job_state(first), {"state": "outside", "ahead": None})
        a = scheduler.request(first)
        b = scheduler.request(next_job)
        try:
            self.assertEqual(scheduler.job_state(first), {"state": "running", "ahead": 0})
            self.assertEqual(scheduler.job_state(next_job), {"state": "waiting", "ahead": 1})
            a.close()
            self.assertTrue(b.wait(0.1))
            self.assertEqual(scheduler.job_state(next_job), {"state": "running", "ahead": 0})
        finally:
            a.close()
            b.close()
        self.assertEqual(scheduler.stats(), {"slots": 1, "busy": 0, "waiting": 0})

if __name__ == "__main__":
    unittest.main()
