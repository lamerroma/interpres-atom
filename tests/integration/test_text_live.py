"""Text adapter against a real Ollama (lab only, Issue #6).

Skipped unless INTERPRES_IT_OLLAMA_URL is set.  Synthetic text only.

Environment:
  INTERPRES_IT_OLLAMA_URL   e.g. http://<ollama>:11434            (required)
  INTERPRES_IT_MODELS       comma list (default: translategemma:12b,
                            rinex20/translategemma3:12b)
  INTERPRES_IT_TIMEOUT      read timeout per request, s (default 180)

Run:
  INTERPRES_IT_OLLAMA_URL=http://<ollama>:11434 \\
  python -m pytest -v tests/integration/test_text_live.py
"""

import os
import re
import threading
import time
import unittest

from text_adapter import Cancelled, OllamaChatClient, TextTranslator, TranslatorSettings
from text_adapter.checks import missing_tokens

URL = os.environ.get("INTERPRES_IT_OLLAMA_URL", "").rstrip("/")
MODELS = [m.strip() for m in os.environ.get(
    "INTERPRES_IT_MODELS", "translategemma:12b,rinex20/translategemma3:12b").split(",") if m.strip()]
TIMEOUT = float(os.environ.get("INTERPRES_IT_TIMEOUT", "180"))

LAYOUT = ("Reactor coolant system\n\n"
          "The reactor pressure vessel is designed for 17.6 MPa and 350 °C.\n"
          "Pipe DN 300, PN 16, tag 1RL21AA001 per IEC 61508.\n\n\n"
          "Item\tValue\tUnit\n"
          "Flow rate\t1 250\tm³/h\n"
          "  - Close the isolation valve before maintenance.\n")


def seps(s):
    return re.findall(r"\s*[\n\t]\s*", s)


@unittest.skipUnless(URL, "INTERPRES_IT_OLLAMA_URL not set")
class LiveTextAdapterTests(unittest.TestCase):
    def tr(self, model):
        return TextTranslator(OllamaChatClient(URL, model, read_timeout=TIMEOUT),
                              TranslatorSettings())

    def result(self, tr, text, src="auto", tgt="Ukrainian"):
        events = list(tr.translate(text, src, tgt, threading.Event()))
        return [e for e in events if e.type == "result"][-1]

    def test_health(self):
        for model in MODELS:
            with self.subTest(model=model):
                self.assertTrue(self.tr(model).health()["ok"])

    def test_layout_identifiers_and_cyrillic(self):
        for model in MODELS:
            with self.subTest(model=model):
                r = self.result(self.tr(model), LAYOUT)
                self.assertEqual(seps(r.text), seps(LAYOUT))
                self.assertRegex(r.text, "[а-яіїєґ]{4}")
                self.assertEqual(missing_tokens("1RL21AA001 IEC 61508 17.6 350 1 250", r.text), [])
                print(f"\n[{model}] warnings={r.warnings} stats={r.stats}\n{r.text}")

    def test_uk_to_en(self):
        for model in MODELS:
            with self.subTest(model=model):
                r = self.result(self.tr(model), "Закрийте відсічну арматуру DN 300.",
                                "Ukrainian", "English")
                self.assertRegex(r.text, "[A-Za-z]{4}")
                self.assertIn("300", r.text)

    def test_long_text_completes_with_progress(self):
        text = "\n\n".join([LAYOUT.strip()] * 30)  # about 9 000 characters
        for model in MODELS[:1]:
            tr = self.tr(model)
            t0 = time.time()
            events = list(tr.translate(text, "auto", "Ukrainian", threading.Event()))
            progress = [e for e in events if e.type == "progress"]
            r = events[-1]
            self.assertEqual(r.type, "result")
            self.assertGreater(progress[0].total, 1)
            self.assertEqual(seps(r.text), seps(text))
            print(f"\n[{model}] long {len(text)} chars in {time.time() - t0:.1f}s, {r.stats}")

    def test_cancel_returns_quickly(self):
        text = "\n\n".join([LAYOUT.strip()] * 30)
        tr = self.tr(MODELS[0])
        cancel = threading.Event()
        stopped = None
        with self.assertRaises(Cancelled):
            for e in tr.translate(text, "auto", "Ukrainian", cancel):
                if e.type == "partial" and stopped is None:
                    cancel.set()
                    stopped = time.time()
        self.assertLess(time.time() - stopped, 5)


if __name__ == "__main__":
    unittest.main()
