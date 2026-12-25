"""Browser check of the text section with a fake Ollama (Issue #6).

Runs tests/ui/text_ui_check.mjs with Node Playwright + Chromium against the
real app served by uvicorn.  Skipped when node or Playwright is missing.
"""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

import translate_server as server
from tests.integration.fake_ollama import FakeOllama

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "ui", "text_ui_check.mjs")


def _playwright_available() -> bool:
    if not shutil.which("node"):
        return False
    probe = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True)
    return probe.returncode == 0


@unittest.skipUnless(_playwright_available(), "node + playwright not installed")
class TextUiBrowserTests(unittest.TestCase):
    def test_text_tab_behaviour(self):
        import uvicorn

        ollama = FakeOllama().start()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        cfg = {"base_url": ollama.url + "/v1", "model": "rinex20/translategemma3:12b",
               "llm_timeout": 10, "retry": 1}
        uv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port,
                                           log_level="warning"))
        with patch.dict(server.CFG, cfg), patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": "", "INTERPRES_POLYGLOT": "0"}):
            t = threading.Thread(target=uv.run, daemon=True)
            t.start()
            try:
                deadline = time.time() + 10
                while not uv.started and time.time() < deadline:
                    time.sleep(0.05)
                env = dict(os.environ)
                proc = subprocess.run(["node", SCRIPT, f"http://127.0.0.1:{port}"],
                                      capture_output=True, text=True, timeout=120, env=env)
            finally:
                uv.should_exit = True
                t.join(10)
                ollama.stop()
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        results = json.loads(proc.stdout.strip().splitlines()[-1])
        failed = {k: v for k, v in results.items() if v != "ok"}
        self.assertEqual(failed, {}, results)
        self.assertEqual(len(results), 9)


if __name__ == "__main__":
    unittest.main()
