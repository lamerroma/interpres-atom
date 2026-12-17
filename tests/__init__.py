"""Keep tests away from the server's real config and statistics.

These variables are read when translate_server is imported, so they must be
set before any test module imports it.
"""
import atexit
import os
import shutil
import tempfile

_TEST_DIR = tempfile.mkdtemp(prefix="interpres-tests-")
atexit.register(shutil.rmtree, _TEST_DIR, ignore_errors=True)
os.environ["INTERPRES_STATS_DB"] = os.path.join(_TEST_DIR, "stats.db")
os.environ["INTERPRES_CONFIG_FILE"] = os.path.join(_TEST_DIR, "translator_config.json")
os.environ.pop("INTERPRES_ADMIN_PASSWORD", None)
os.environ["INTERPRES_ANNOUNCEMENT_FILE"] = os.path.join(_TEST_DIR, "announcement.json")
