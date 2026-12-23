"""/translate with the v2 text adapter against a fake Ollama over real HTTP."""

import json
import os
import re
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import translate_server as server
from tests.gateway.servers import ServerThread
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

    def test_number_format(self):
        text = "The test ran 10,000 h at 12.5 MPa."
        with patch.object(self.ollama, "answer", return_value="Випробування: 10 000 год, 12.5 МПа."):
            for options, expected in (({}, "10,000 год, 12.5 МПа"),
                                      ({"number_format": "source"}, "10,000 год, 12.5 МПа"),
                                      ({"number_format": "target"}, "10\u00a0000 год, 12,5 МПа")):
                res = next(e for e in self.post(text, **options) if e["type"] == "result")
                self.assertEqual(res["text"], f"Випробування: {expected}.")
        resp = self.client.post("/translate", json={"text": text, "lang_to": "Ukrainian",
                                                    "number_format": "x"})
        self.assertEqual(resp.status_code, 422)

    def test_lost_abbreviation_is_asked_for_again(self):
        def answer(prompt):
            return "Тиск у першому контурі (RCS) зріс." if "must contain" not in prompt \
                else json.dumps({"1": "Тиск ECCS і RCS зріс."}, ensure_ascii=False)
        with patch.object(self.ollama, "answer", side_effect=answer):
            res = next(e for e in self.post("The ECCS and RCS pressure rose.") if e["type"] == "result")
        self.assertEqual(res["text"], "Тиск ECCS і RCS зріс.")
        self.assertIn("ECCS = САОЗ (ECCS)", self.ollama.prompts[0])
        self.assertEqual(len(self.ollama.prompts), 2)

    def test_text_is_not_logged(self):
        secret = "Confidential 4711 reactor"
        with self.assertLogs("translator", level="INFO") as logs:
            server.log.info("marker")
            with patch.dict(server.CFG, {"base_url": "http://127.0.0.1:9/v1"}):
                self.post(secret)
        self.assertNotIn("Confidential", "\n".join(logs.output))


class StopTests(unittest.TestCase):
    """The Stop button over real HTTP.

    ``TestClient`` runs the application to its end before it hands over the
    first byte of a "stream", so with it /stop always came after the
    translation (404), whatever the server did."""

    def setUp(self):
        self.ollama = FakeOllama(delay=0.05).start()
        self.addCleanup(self.ollama.stop)
        cfg = patch.dict(server.CFG, {"base_url": self.ollama.url + "/v1", "max_chars": 30000,
                                      "model": "rinex20/translategemma3:12b"})
        cfg.start()
        self.addCleanup(cfg.stop)
        env = patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": ""})
        env.start()
        self.addCleanup(env.stop)
        self.web = ServerThread(server.app).start()
        self.addCleanup(self.web.stop)
        self.events = []

    def browser(self):
        client = httpx.Client(base_url=self.web.url, timeout=20, trust_env=False)
        self.addCleanup(client.close)
        client.get("/limits")
        return client

    def translate(self, client):
        """Start a translation of about 5 s; returns (thread, request id)."""
        def run():
            with client.stream("POST", "/translate", json={
                    "text": "A long sentence to translate slowly. " * 3,
                    "lang_from": "auto", "lang_to": "Ukrainian"}) as resp:
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        self.events.append(json.loads(line[6:]))
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.wait(lambda: any(e["type"] == "partial" for e in self.events) or self.ollama.active)
        return t, next(e["text"] for e in self.events if e["type"] == "id")

    def wait(self, pred, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline and not pred():
            time.sleep(0.01)
        self.assertTrue(pred())

    def test_stop_cancels_running_translation_and_frees_ollama(self):
        client = self.browser()
        t, request_id = self.translate(client)
        self.assertEqual(self.ollama.active, 1)
        self.assertEqual(client.post(f"/stop/{request_id}").status_code, 200)
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertFalse(any(e["type"] in ("result", "error") for e in self.events))
        self.assertEqual(self.events[-1]["type"], "done")
        self.wait(lambda: self.ollama.active == 0, 3)  # generation stopped, not left running
        self.assertEqual(len(server._active), 0)
        self.assertEqual(client.post(f"/stop/{request_id}").status_code, 404)

    def test_other_session_cannot_stop(self):
        t, request_id = self.translate(self.browser())
        self.assertEqual(self.browser().post(f"/stop/{request_id}").status_code, 404)
        self.assertEqual(self.ollama.active, 1)        # still being translated
        t.join(15)
        self.assertTrue(any(e["type"] == "result" for e in self.events))

    def test_closed_browser_stops_the_translation(self):
        client = self.browser()
        with client.stream("POST", "/translate", json={
                "text": "A long sentence to translate slowly. " * 3,
                "lang_to": "Ukrainian"}) as resp:
            lines = resp.iter_lines()      # dropping it would close the connection
            next(lines)
            self.wait(lambda: self.ollama.active)
        self.wait(lambda: self.ollama.active == 0 and len(server._active) == 0, 5)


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
