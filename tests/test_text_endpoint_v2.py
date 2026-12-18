"""/translate with the v2 text adapter against a fake Ollama over real HTTP."""

import json
import os
import re
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import translate_server as server
from tests.integration.fake_ollama import FakeOllama


def sse_events(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


class TextEndpointV2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ollama = FakeOllama().start()

    @classmethod
    def tearDownClass(cls):
        cls.ollama.stop()

    def setUp(self):
        self.ollama.prompts.clear()
        self.ollama.delay = 0
        self.cfg = patch.dict(server.CFG, {"base_url": self.ollama.url + "/v1",
                                           "model": "rinex20/translategemma3:12b",
                                           "llm_timeout": 10, "retry": 1})
        self.cfg.start()
        self.env = patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": ""})
        self.env.start()
        self.client = TestClient(server.app)

    def tearDown(self):
        self.cfg.stop()
        self.env.stop()

    def post(self, text, **kw):
        resp = self.client.post("/translate", json={"text": text, "lang_from": "auto",
                                                    "lang_to": "Ukrainian", **kw})
        self.assertEqual(resp.status_code, 200)
        return sse_events(resp.text)

    def test_layout_and_protocol(self):
        text = "Title\n\nThe reactor coolant\nsystem removes heat.\n\tA\t12.5\tTH-01"
        events = self.post(text)
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "id")
        self.assertIn("queue", types)
        self.assertIn("progress", types)
        self.assertEqual(types[-1], "done")
        res = next(e for e in events if e["type"] == "result")
        self.assertEqual(res["format"], "text")
        self.assertEqual(res["text"], "UK<Title>\n\nUK<The reactor coolant system removes heat.>"
                                      "\n\tUK<A>\t12.5\tTH-01")
        self.assertEqual(len(self.ollama.prompts), 1)

    def test_both_models_work(self):
        for model in ("translategemma:12b", "rinex20/translategemma3:12b"):
            with patch.dict(server.CFG, {"model": model}):
                res = next(e for e in self.post("Close the valve.") if e["type"] == "result")
            self.assertEqual(res["text"], "UK<Close the valve.>")

    def test_unknown_model_gives_safe_error(self):
        with patch.dict(server.CFG, {"model": "missing:1b"}):
            events = self.post("Close the valve.")
        err = next(e for e in events if e["type"] == "error")
        self.assertIn("Модель перекладу не знайдена", err["text"])
        self.assertNotIn("127.0.0.1", json.dumps(events))

    def test_ollama_down_gives_safe_error_without_address(self):
        with patch.dict(server.CFG, {"base_url": "http://127.0.0.1:9/v1"}):
            events = self.post("Hello.")
        err = next(e for e in events if e["type"] == "error")
        self.assertIn("недоступний", err["text"])
        self.assertNotIn("127.0.0.1", json.dumps(events, ensure_ascii=False))
        self.assertNotIn(":9", err["text"])

    def test_too_long_and_empty(self):
        with patch.dict(server.CFG, {"max_chars": 5}):
            err = next(e for e in self.post("123456") if e["type"] == "error")
        self.assertIn("занадто довгий", err["text"])
        err = next(e for e in self.post("   \n ") if e["type"] == "error")
        self.assertEqual(err["text"], "Введіть текст")
        self.assertEqual(self.ollama.prompts, [])

    def test_html_and_markdown_are_plain_text(self):
        text = "a <b>bold</b> & *star* pump_A_1\n\n# 12 valve"
        res = next(e for e in self.post(text) if e["type"] == "result")
        self.assertEqual(res["text"], "UK<a <b>bold</b> & *star* pump_A_1>\n\nUK<# 12 valve>")

    def test_legacy_switch_uses_v1_path(self):
        with patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": "legacy"}), \
                patch.object(server, "_translate_plain_text", return_value="LEGACY") as legacy:
            res = next(e for e in self.post("Hello.") if e["type"] == "result")
        self.assertEqual(res["text"], "LEGACY")
        legacy.assert_called_once()
        self.assertEqual(server._text_engine(), "v2")

    def test_stop_cancels_running_translation_and_frees_ollama(self):
        self.ollama.delay = 0.05
        owner_client = self.client
        owner_client.get("/limits")
        events = []

        def run():
            with owner_client.stream("POST", "/translate", json={
                    "text": "A long sentence to translate slowly. " * 3,
                    "lang_from": "auto", "lang_to": "Ukrainian"}) as resp:
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[6:]))

        t = threading.Thread(target=run)
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline and not any(e["type"] == "partial" for e in events):
            time.sleep(0.02)
        request_id = next(e["text"] for e in events if e["type"] == "id")
        self.assertEqual(owner_client.post(f"/stop/{request_id}").status_code, 200)
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertFalse(any(e["type"] == "result" for e in events))
        self.assertEqual(events[-1]["type"], "done")
        deadline = time.time() + 3
        while time.time() < deadline and self.ollama.active:
            time.sleep(0.02)
        self.assertEqual(self.ollama.active, 0)  # generation stopped, not left running

    def test_other_session_cannot_stop(self):
        self.ollama.delay = 0.02
        ids = []

        def run():
            with self.client.stream("POST", "/translate", json={
                    "text": "Sentence number one. " * 3, "lang_to": "Ukrainian"}) as resp:
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        e = json.loads(line[6:])
                        if e["type"] == "id":
                            ids.append(e["text"])

        t = threading.Thread(target=run)
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline and not ids:
            time.sleep(0.01)
        other = TestClient(server.app)
        other.get("/limits")
        self.assertEqual(other.post(f"/stop/{ids[0]}").status_code, 404)
        t.join(10)

    def test_text_is_not_logged(self):
        secret = "Confidential 4711 reactor"
        with self.assertLogs("translator", level="INFO") as logs:
            server.log.info("marker")
            with patch.dict(server.CFG, {"base_url": "http://127.0.0.1:9/v1"}):
                self.post(secret)
        self.assertNotIn("Confidential", "\n".join(logs.output))


class TextUiStaticTests(unittest.TestCase):
    """The page keeps the v1 behaviour: translate only on the button."""

    @classmethod
    def setUpClass(cls):
        cls.html = TestClient(server.app).get("/").text

    def test_ui_uses_plain_text_endpoint(self):
        self.assertIn("fetch('/translate', {", self.html)
        self.assertNotIn("fetch('/translate-html'", self.html)
        self.assertIn('contenteditable="plaintext-only"', self.html)

    def test_no_translation_on_input_or_paste(self):
        for event in ("input", "paste", "drop", "keyup", "change"):
            for m in re.finditer(rf"addEventListener\('{event}',(.*?)\n\}}\);", self.html, re.S):
                self.assertNotIn("doTranslate", m.group(1), event)
        self.assertIn("getData('text/plain')", self.html)

    def test_plain_result_is_not_rendered_as_html(self):
        self.assertIn("resultEl.textContent = text;", self.html)
        self.assertNotIn("resultEl.innerHTML = text;", self.html)


if __name__ == "__main__":
    unittest.main()
