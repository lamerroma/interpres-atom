import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import translate_server as server


class StatsPrivacyTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._dir.name, "stats.db")
        self._patch = patch.object(server, "STATS_DB", self.db)
        self._patch.start()
        server.init_stats_db()

    def tearDown(self):
        self._patch.stop()
        self._dir.cleanup()

    def test_file_name_is_never_stored(self):
        server.log_stat(
            ip="10.0.0.1", kind="file", filename="Звіт АЕС секретно.docx",
            file_ext="docx", lang_from="English", lang_to="Ukrainian",
            chars=10, pages=1, duration=1.0, status="error",
            error="Не вдалось відкрити Звіт АЕС секретно.docx",
        )
        row = server.get_recent_stats(1)[0]
        self.assertIsNone(row["filename"])
        self.assertEqual(row["file_ext"], "docx")
        self.assertNotIn("Звіт АЕС", row["error"])
        self.assertIn("<file>", row["error"])
        with open(self.db, "rb") as fh:
            self.assertNotIn("Звіт АЕС".encode("utf-8"), fh.read())

    def test_error_text_is_truncated(self):
        server.log_stat(kind="text", status="error", error="x" * 5000)
        self.assertEqual(len(server.get_recent_stats(1)[0]["error"]), 300)

    def test_existing_file_names_are_scrubbed_on_startup(self):
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO stats (timestamp, kind, filename, file_ext, status) "
            "VALUES ('2026-01-01T00:00:00', 'file', 'old-secret-name.pdf', 'pdf', 'success')"
        )
        conn.commit()
        conn.close()

        server.init_stats_db()

        row = server.get_recent_stats(1)[0]
        self.assertIsNone(row["filename"])
        with open(self.db, "rb") as fh:
            self.assertNotIn(b"old-secret-name", fh.read())

    def test_admin_shows_format_not_file_name(self):
        self.assertNotIn("${escapeHtml(r.filename)}", server.ADMIN_HTML)
        self.assertNotIn("row.filename", server.ADMIN_HTML)


if __name__ == "__main__":
    unittest.main()
