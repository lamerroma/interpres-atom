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
        # Free text is never stored: only an allowlisted code.
        self.assertEqual(row["error"], "internal_error")
        with open(self.db, "rb") as fh:
            self.assertNotIn("Звіт АЕС".encode("utf-8"), fh.read())

    def test_known_error_code_is_stored_as_is(self):
        server.log_stat(kind="text", status="error", error="llm_timeout")
        self.assertEqual(server.get_recent_stats(1)[0]["error"], "llm_timeout")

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
        with open(os.path.join(server.STATIC_DIR, "admin.js"), encoding="utf-8") as fh:
            self.assertNotIn("filename", fh.read())


if __name__ == "__main__":
    unittest.main()
