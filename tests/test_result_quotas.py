"""RAM quotas for finished results (file + preview)."""
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server
from session_store import ResultQuotaError, ResultStore


class ResultStoreQuotaTests(unittest.TestCase):
    def store(self, **kw):
        return ResultStore(ttl_seconds=60, **kw)

    def test_per_owner_count_drops_owners_oldest(self):
        s = self.store(max_owner_items=2)
        a = s.put("alice", "a", b"1", "t")
        b = s.put("alice", "b", b"2", "t")
        bob = s.put("bob", "x", b"3", "t")
        c = s.put("alice", "c", b"4", "t")
        self.assertIsNone(s.get(a, "alice"))
        self.assertIsNotNone(s.get(b, "alice"))
        self.assertIsNotNone(s.get(c, "alice"))
        self.assertIsNotNone(s.get(bob, "bob"))

    def test_per_owner_bytes_drop_oldest_and_refuse_oversize(self):
        s = self.store(max_owner_bytes=10)
        a = s.put("alice", "a", b"x" * 6, "t")
        b = s.put("alice", "b", b"x" * 6, "t")
        self.assertIsNone(s.get(a, "alice"))
        self.assertIsNotNone(s.get(b, "alice"))
        with self.assertRaises(ResultQuotaError):
            s.put("alice", "big", b"x" * 11, "t")
        self.assertIsNotNone(s.get(b, "alice"))

    def test_total_quota_never_evicts_other_owners(self):
        s = self.store(max_total_bytes=10)
        bob = s.put("bob", "x", b"x" * 8, "t")
        with self.assertRaises(ResultQuotaError):
            s.put("alice", "a", b"x" * 5, "t")
        self.assertIsNotNone(s.get(bob, "bob"))
        self.assertEqual(s.total_bytes(), 8)
        # Bob may replace his own old result to make room.
        s.put("bob", "y", b"x" * 9, "t")
        self.assertIsNone(s.get(bob, "bob"))
        self.assertEqual(s.total_bytes(), 9)

    def test_preview_counts_towards_quota(self):
        s = self.store(max_owner_bytes=10)
        old = s.put("alice", "a", b"x" * 4, "t")
        rid = s.put("alice", "b", b"x" * 4, "t")
        self.assertTrue(s.set_preview(rid, "alice", b"p" * 5))   # drops "a"
        self.assertIsNone(s.get(old, "alice"))
        self.assertEqual(s.total_bytes(), 9)
        self.assertFalse(s.set_preview(rid, "alice", b"p" * 7))  # 4 + 7 > 10
        self.assertEqual(s.get(rid, "alice").preview_html, b"p" * 5)

    def test_expired_results_free_quota(self):
        now = [0.0]
        s = ResultStore(ttl_seconds=10, clock=lambda: now[0], max_total_bytes=10)
        s.put("bob", "x", b"x" * 8, "t")
        now[0] = 11
        s.put("alice", "a", b"x" * 8, "t")
        self.assertEqual(s.total_bytes(), 8)


class ResultQuotaEndpointTests(unittest.TestCase):
    def test_file_translation_rejected_when_server_quota_full(self):
        def fake(content, base_name, lang_from, lang_to, stop_event):
            yield ("done", "out.txt", "text/plain", b"y" * 100)

        store = ResultStore(ttl_seconds=60, max_total_bytes=50)
        client = TestClient(server.app)
        client.get("/limits")
        with patch.object(server, "_results", store), \
             patch.object(server, "translate_txt_bytes", fake):
            resp = client.post("/translate-file",
                               files={"file": ("a.txt", b"hi", "text/plain")},
                               data={"lang_from": "English", "lang_to": "Ukrainian"})
        events = [json.loads(l[6:]) for l in resp.text.splitlines() if l.startswith("data: ")]
        self.assertFalse([e for e in events if e["type"] == "download"])
        err = next(e for e in events if e["type"] == "error")
        self.assertEqual(err["text"], server.error_codes.message("result_quota"))
        self.assertEqual(len(store), 0)


if __name__ == "__main__":
    unittest.main()
