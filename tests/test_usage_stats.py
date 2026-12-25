"""Usage for a period: by IP, by hour, CSV, and what stays when records go."""

import csv
import datetime
import io
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server
from announcement import AnnouncementStore

NOW = datetime.datetime.now().replace(microsecond=0)


def log(hours_ago=0.0, ip="192.0.2.1", kind="polyglot", status="success", **more):
    when = NOW - datetime.timedelta(hours=hours_ago)
    server.log_stat(timestamp=when.isoformat(), ip=ip, kind=kind, status=status,
                    **{"lang_from": "English", "lang_to": "Ukrainian", "duration": 10.0, **more})


class UsageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, value in {"STATS_DB": os.path.join(folder.name, "s.db"), "ADMIN_ENV_PASSWORD": "usage-pass",
                            "ANNOUNCEMENT": AnnouncementStore(os.path.join(folder.name, "a.json"))}.items():
            p = patch.object(server, name, value)
            p.start()
            self.addCleanup(p.stop)
        server.init_stats_db()
        self.client = TestClient(server.app)
        self.client.auth = ("admin", "usage-pass")

    def usage(self, hours):
        r = self.client.get("/admin/usage", params={"since": NOW.timestamp() - hours * 3600})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_by_ip_and_period(self):
        log(chars=1000, waited_ms=4000)
        log(chars=500, waited_ms=0)
        log(chars=99, status="error", error="model_not_found", duration=0)
        log(ip="192.0.2.2", kind="file", file_ext="docx", size_bytes=2048, waited_ms=8000,
            status="error", error="doc_needs_review")
        log(ip="192.0.2.2", kind="file", file_ext="pdf", size_bytes=1024, pages=3, status="stopped")
        log(hours_ago=50, ip="192.0.2.3")
        day = self.usage(24)
        self.assertEqual([r["ip"] for r in day["by_ip"]], ["192.0.2.1", "192.0.2.2"])
        first, second = day["by_ip"]
        self.assertEqual((first["jobs"], first["texts"], first["errors"], first["chars"], first["worked_ms"]),
                         (3, 3, 1, 1500, 16000))          # a refused text is no translated volume
        self.assertEqual((first["waited_avg_ms"], first["waited_max_ms"]), (2000, 4000))
        self.assertEqual((second["files"], second["bytes"], second["pages"], second["stopped"], second["errors"]),
                         (2, 2048, 0, 1, 1))
        self.assertEqual(second["last"], NOW.timestamp())
        self.assertEqual((day["total"]["jobs"], day["total"]["waited_avg_ms"]), (5, 4000))
        self.assertEqual(sum(h["jobs"] for h in day["hours"]), 5)
        self.assertEqual(day["hours"][-1]["time"], NOW.replace(minute=0, second=0).timestamp())
        week = self.usage(24 * 7)
        self.assertEqual((week["total"]["jobs"], len(week["by_ip"]), len(week["hours"])), (6, 3, 2))
        self.assertLess(week["first"], day["hours"][0]["time"])

    def test_empty(self):
        data = self.usage(24)
        self.assertEqual((data["total"]["jobs"], data["total"]["chars"], data["by_ip"], data["hours"], data["first"]),
                         (0, 0, [], [], None))
        self.assertIsNone(data["total"]["waited_avg_ms"])

    def test_csv(self):
        log(kind="file", file_ext="xlsx", size_bytes=1500, waited_ms=2400, status="error", error="doc_needs_review")
        log(chars=7)
        offset = 330
        rows = {}
        for what in ("ip", "jobs"):
            r = self.client.get("/admin/usage/export", params={"what": what, "since": NOW.timestamp() - 60, "offset": offset})
            self.assertTrue(r.content.startswith(b"\xef\xbb\xbf"))
            rows[what] = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig")), delimiter=";"))
        self.assertEqual(rows["ip"][0]["Завдань"], "2")
        first, second = rows["jobs"]
        here = datetime.timezone(datetime.timedelta(minutes=offset))
        self.assertEqual(first["Час (UTC+05:30)"], NOW.astimezone(here).strftime("%Y-%m-%d %H:%M:%S"))
        self.assertEqual((first["Що"], first["Розмір файла, КБ"], first["З них у черзі, с"], first["Результат"]),
                         ("XLSX", "2", "2", "неповний"))
        self.assertTrue(first["Причина"])
        self.assertEqual((second["Що"], second["Символів"], second["З них у черзі, с"]), ("текст", "7", ""))

    def test_wrong_parameters_and_password(self):
        for bad in ("since=-1", "since=1e30", "since=nan", ""):
            self.assertEqual(self.client.get("/admin/usage?" + bad).status_code, 422, bad)
        for bad in ("what=all&since=0", "what=ip&since=0&offset=9999"):
            self.assertEqual(self.client.get("/admin/usage/export?" + bad).status_code, 422, bad)
        self.client.auth = None
        for path in ("/admin/usage?since=0", "/admin/usage/export?what=ip&since=0"):
            self.assertEqual(self.client.get(path).status_code, 401)

    def test_text_of_a_request_does_not_get_into_the_statistics(self):
        log(kind="file", file_ext=" Іваненко", lang_from="=1+1", lang_to="секрет")
        row = server.get_recent_stats(1)[0]
        self.assertEqual((row["file_ext"], row["lang_from"], row["lang_to"]), ("інший", None, None))

    def test_totals_keep_what_is_deleted(self):
        log(hours_ago=24 * 40, chars=5, pages=2)
        log(hours_ago=24 * 40, status="stopped")
        log(chars=3)
        before = server.get_stats_summary()
        self.assertEqual(server.purge_old_stats(30, time.time()), 2)
        self.assertEqual(server.get_stats_summary(), before)
        with patch.object(server, "_STATS_KEEP", 2):
            for _ in range(3):
                log(chars=1)
        self.assertEqual(len(server.get_recent_stats(100)), 2)
        after = server.get_stats_summary()
        self.assertEqual((after["total"], after["total_chars"], after["stopped"]), (6, 11, 1))

    def test_database_of_an_older_version(self):
        with sqlite3.connect(server.STATS_DB) as conn:
            conn.execute("DROP TABLE stats")
            conn.execute("CREATE TABLE stats (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, ip TEXT, "
                         "kind TEXT NOT NULL, filename TEXT, file_ext TEXT, lang_from TEXT, lang_to TEXT, chars INTEGER, "
                         "pages INTEGER, duration REAL, status TEXT NOT NULL, error TEXT)")
            conn.execute("INSERT INTO stats (timestamp, ip, kind, status) VALUES (?, 'x', 'text', 'success')",
                         (NOW.isoformat(),))
        server.init_stats_db()
        server.init_stats_db()
        log(waited_ms=5)
        self.assertEqual(self.usage(1)["total"]["jobs"], 2)

    def test_gpu_history_covers_a_working_day(self):
        with server._stats_conn() as conn:
            for hours in (7, 11, 13):
                conn.execute("INSERT INTO gpu_metrics (timestamp, gpu_index, name) VALUES (?, 0, 'GPU')",
                             (time.time() - hours * 3600,))
            conn.commit()
        seen = {h: (r["hours"], len(r["points"])) for h in (6, 8, 12, 99)
                for r in [self.client.get(f"/admin/gpu-history?hours={h}").json()]}
        self.assertEqual(seen, {6: (6, 0), 8: (8, 1), 12: (12, 2), 99: (12, 2)})


if __name__ == "__main__":
    unittest.main()
