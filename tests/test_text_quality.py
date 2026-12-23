"""Regression tests of the text adapter's technical content: numbers, units,
negations, abbreviations, JSON, foreign lines.  The model answers used here
as fixtures are real ones, recorded on the lab GPU on 2026-12-23
(rinex20/translategemma3:12b and translategemma:12b) unless noted.  They test
the code around the model; language quality is judged only on a real model
(tools/text_prompt_compare.py)."""

import json
import threading
import unittest

from text_adapter import Cancelled, TextTranslator, TranslatorSettings
from text_adapter import checks, literals, locales
from text_adapter import numfmt, segments
from text_adapter.engine import number_warnings, source_locale
from tests.test_text_adapter import FakeClient, as_asked, batch_of

EN, UK = "English", "Ukrainian"


def translate(text, answer, lang_from=EN, lang_to=UK, abbreviations=None, **settings):
    client = FakeClient(answer)
    stages = []
    tr = TextTranslator(client, TranslatorSettings(**settings), abbreviations=abbreviations,
                        trace=lambda stage, src, out: stages.append((stage, out)))
    events = list(tr.translate(text, lang_from, lang_to, threading.Event()))
    return events[-1], client, stages


class EquivalentTests(unittest.TestCase):
    def test_other_wordings_are_equal(self):
        for src, out in (
                ("48-hour test", "48-годинний тест"), ("48-hour test", "тест тривалістю 48 годин"),
                ("3-out-of-4 logic", "логіка \"3 з 4\""), ("2-out-of-4", "2 із 4"),
                ("2oo4 voting", "голосування 2 з 4"), ("two-out-of-four", "двох з чотирьох каналів"),
                ("3 out of 4 channels", "3 канали з 4"), ("3-out-of-4", "3 з 4 (3-out-of-4)"),
                ("in Q1", "у першому кварталі"), ("in Q1 2026", "у I кварталі 2026 року"),
                ("in Q1", "за перший квартал (Q1)"), ("in the third quarter", "у 3-му кварталі"),
                ("a 3-way valve", "триходовий клапан"), ("a 4-loop plant", "чотирипетльова установка"),
                ("10-mm gap", "зазор 10 мм"), ("110-kV line", "лінія 110 кВ"),
                ("RCS 15.7 MPa", "перший контур (RCS) 15,7 МПа"), ("10,000 MWh", "10 000 МВт-год")):
            with self.subTest(src=src, out=out):
                self.assertEqual(checks.compare(src, out, EN, UK).count, 0)
                back = checks.compare(out, src, UK, EN)
                self.assertEqual((back.missing, back.units), ([], []))

    def test_real_changes_are_still_found(self):
        for src, out in (
                ("48-hour test", "тест"), ("48-hour test", "24-годинний тест"),
                ("48-hour test", "48-хвилинний тест"), ("3-out-of-4", "4 з 3"),
                ("3-out-of-4", "2 з 4"), ("3-out-of-4 logic", "логіка"),
                ("3-out-of-4", "3 з 4, 3 з 4"), ("in Q1", "у другому кварталі"),
                ("in Q1", "у кварталі"), ("breaker Q1", "вимикач першого кварталу"),
                ("3-way valve", "двоходовий клапан"), ("3-way valve", "клапан"),
                ("110-kV line", "лінія 11 кВ"), ("tag TH-01", "TH-01, TH-01"),
                ("pipe DN 300", "труба DN 300, DN 300")):
            with self.subTest(src=src, out=out):
                self.assertGreater(checks.compare(src, out, EN, UK).changes, 0)


class NumberTests(unittest.TestCase):
    def ok(self, src, out, lang=EN):
        with self.subTest(src=src, out=out):
            self.assertEqual(checks.compare(src, out, lang, UK).count, 0)

    def bad(self, src, out, lang=EN):
        with self.subTest(src=src, out=out):
            self.assertGreater(checks.compare(src, out, lang, UK).changes, 0)

    def test_negative_ranges_and_fractions(self):
        for src, out in (("from -40 to +50 °C", "від −40 до +50 °C"),
                         ("-20...-10 °C", "від -20 до -10 °C"), ("-20–-10 °C", "–20…–10 °C"),
                         ("-20–-10 °C", "від мінус 20 до мінус 10 °C"), (".5 mm", "0,5 мм"),
                         ("5-10 MPa", "від 5 до 10 МПа"), ("1.2E-05 per year", "1,2×10⁻⁵ на рік"),
                         ("10^-6", "10⁻⁶"), ("1,234.5 kg", "1 234,5 кг")):
            self.ok(src, out)
        for src, out in (("-20...-10 °C", "від -20 до 10 °C"), ("-40 °C", "40 °C"),
                         (".5 mm", "5 мм"), ("5-10 MPa", "5 МПа"), ("10^-6", "10^6"),
                         ("1.2E-05", "1,2E-06"), ("10,000 h", "1 000 год"),
                         ("10,000 h", "10,0 год")):
            self.bad(src, out)

    def test_locale_of_the_source(self):
        self.ok("1.234,5 kg", "1 234,5 кг", "German")
        self.ok("1.234 kg", "1 234 кг", "German")
        self.ok("1.234.567 kg", "1 234 567 кг", "German")
        self.bad("1.234 kg", "1 234 кг", "English")
        self.bad("1,234 kg", "1 234 кг", "Polish")
        # another number of the text contradicts the language: undecided
        self.assertEqual(checks.compare("1.234 kg, 12.5 bar", "1 234 кг, 12,5 бар", "German", UK)
                         .ambiguous, [("1.234", "1 234")])

    def test_a_comma_is_not_guessed(self):
        issues = checks.compare("Mass 10,000 kg", "Маса 10 000 кг", "auto", UK)
        self.assertEqual((issues.changes, issues.ambiguous), (0, [("10,000", "10 000")]))
        self.assertIn("двояко", number_warnings([issues])[0])
        # a value that is neither 10000 nor 10.000 is a change in any case
        self.assertGreater(checks.compare("Mass 10,000 kg", "Маса 1 000 кг", "auto", UK).changes, 0)

    def test_language_detection(self):
        self.assertEqual(locales.detect("The pump and the valve"), EN)
        self.assertEqual(locales.detect("Насос і клапан"), UK)
        for text in ("Mass 1,234 kg", "Der Druck und die Temperatur", "Насос", "",
                     "La pression et la température de la pompe"):
            self.assertEqual(locales.detect(text), "", text)
        self.assertEqual(source_locale("The mass is 10,000 kg", "auto"), EN)
        self.assertEqual(source_locale("The mass is 10,000 kg at 12,5 MPa", "auto"), "auto")
        self.assertEqual(source_locale("The mass is 10,000 kg", "German"), "German")


class NumberFormatTests(unittest.TestCase):
    def to(self, src, expected, lang_from=EN, lang_to=UK):
        with self.subTest(src=src):
            out = numfmt.localize(src, src, lang_from, lang_to).replace(locales.NBSP, " ")
            self.assertEqual(out, expected)

    def test_quantities_are_localized(self):
        self.to("10,000 h at 12.5 MPa, 1,234.5 kg", "10 000 h at 12,5 MPa, 1 234,5 kg")
        self.to("-20.5…-10.5 °C, 5.5-10.5 MPa", "-20,5…-10,5 °C, 5,5-10,5 MPa")
        self.to("factor 1.25; 1.2×10^-5; about 0.35", "factor 1,25; 1,2×10^-5; about 0,35")
        self.to("pump 12.5 MPa, step 0.5 mm", "pump 12,5 MPa, step 0,5 mm")
        self.to("1500 rpm, 2026", "1500 rpm, 2026")                    # no groups added
        self.to("12,5 МПа, 10 000 год, 1 234,5 кг", "12.5 МПа, 10,000 год, 1,234.5 кг", UK, EN)

    def test_names_are_not_localized(self):
        for text in ("IP 192.168.10.25", "http://10.0.0.1:8080/v1.5", "firmware version 2.10.3",
                     "version 2.5", "v2.0", "Rev. 0.9", "Python 3.12", "TLS 1.2",
                     "Section 4.2", "Sections 4.2, 4.3 and 5.1", "Table 3.1", "4.2 Safety systems",
                     "IEC 61508-2.1", "ISO 10.5", "DN 1.5", "ДБН В.2.6-98:2009", "ASME B31.1",
                     "tag 1RL21AA001.10", "pump P-1.5", "UO2, U-235, Zr-1.0Nb, (U0.9Gd0.1)O2",
                     "14.03.2025", "timeout=0.5", "rooms 101,102", "розділ 4.2", "п. 3.1", "clause 4.2 A"):
            self.to(text, text)

    def test_long_lists_are_fast(self):
        text = "sections " + "1," * 25 + " zz 12.5 MPa"
        self.to(text, text.replace("12.5", "12,5"))

    def test_ambiguous_numbers_stay(self):
        self.to("Mass 10,000 kg", "Mass 10,000 kg", "auto")
        self.to("Mass 10,000 kg at 12,5 MPa", "Mass 10,000 kg at 12,5 MPa", EN)

    def test_modes_of_the_engine(self):
        src = "The test ran 10,000 h at 12.5 MPa per Section 4.2."
        real = lambda p: "Випробування тривало 10 000 год при 12,5 МПа згідно з розділом 4.2."
        for lang in (EN, "auto"):
            kept, client, _ = translate(src, real, lang)
            self.assertEqual(kept.text, "Випробування тривало 10,000 год при 12.5 МПа "
                                        "згідно з розділом 4.2.")
            self.assertEqual(len(client.prompts), 1)
            local, client, _ = translate(src, real, lang, number_format="target")
            self.assertEqual(local.text.replace(locales.NBSP, " "),
                             "Випробування тривало 10 000 год при 12,5 МПа згідно з розділом 4.2.")
            self.assertEqual((local.warnings, len(client.prompts)), ([], 1))

    def test_a_changed_value_is_never_hidden(self):
        for mode in ("source", "target"):
            r, _, _ = translate("The pressure is 12.5 MPa.",
                                lambda p: as_asked(p, "Тиск становить 125 МПа."), number_format=mode)
            self.assertIn("125", r.text)
            self.assertEqual(len(r.warnings), 2)


class ForeignLineTests(unittest.TestCase):
    SRC = "Temperature must stay between -40 and 50 °C for 10,000 hours starting from Q1 2026."
    GOOD = ("Температура повинна підтримуватися в межах від -40 до 50 °C протягом 10 000 годин, "
            "починаючи з першого кварталу 2026 року.")

    def test_correct_translation_is_not_asked_for_again(self):
        """The cause of the defect: "Q1" → "перший квартал" counted as a loss."""
        for lang in (EN, "auto"):
            r, client, _ = translate(self.SRC, lambda p: self.GOOD, lang)
            self.assertEqual(len(client.prompts), 1)
            self.assertNotIn("\n", r.text)

    def test_copied_list_is_removed(self):
        for echo in ("10,000, Q1\n", "10,000, Q1\n\n", "10,000\nQ1\n", "Q1, 48-hour, 10,000\n\n"):
            src = self.SRC.replace("for 10,000", "in a 48-hour test for 10,000")
            self.assertEqual(checks.strip_echo(src, echo + self.GOOD), self.GOOD)
        self.assertEqual(checks.strip_echo("a\nb", "10\nb"), "10\nb")

    def test_an_answer_that_is_only_the_list_is_refused(self):
        """rinex20 stops at a blank line, so the copied list may be all of it."""
        self.assertFalse(checks.acceptable(self.SRC, "10,000, Q1"))
        r, client, _ = translate(
            self.SRC, lambda p: as_asked(p, self.GOOD if batch_of(p) else "10,000, Q1"))
        self.assertTrue(r.text.startswith("Температура"))
        self.assertEqual(len(client.prompts), 2)

    def test_options_and_comments_are_not_shown_as_the_translation(self):
        chat = ("Here are a few options for translating the sentence:\n\n**Option 1:**\n\n> "
                + self.GOOD + "\n\n**Explanation of choices:**\n\n* text")
        r, client, stages = translate(self.SRC, lambda p: as_asked(p, self.GOOD) if batch_of(p) else chat)
        self.assertNotIn("Option", r.text)
        self.assertNotIn("\n", r.text)
        self.assertEqual([s for s, _ in stages], ["raw", "retry_raw", "retry_post", "post"])

    def test_a_retry_with_foreign_lines_is_refused(self):
        def answer(p):
            return as_asked(p, "Примітка\nТруба DN 300 відкрита") if batch_of(p) else "Труба 300 мм відкрита"
        r, _, _ = translate("Pipe DN 300 is open", answer)
        self.assertEqual(r.text, "Труба 300 мм відкрита")
        self.assertIn("DN 300", r.warnings[0])

    def test_stop_during_the_second_attempt(self):
        cancel = threading.Event()

        def answer(p):
            if batch_of(p):
                cancel.set()
                return Cancelled()
            return "Труба 300 мм"
        tr = TextTranslator(FakeClient(answer))
        with self.assertRaises(Cancelled):
            list(tr.translate("Pipe DN 300", EN, UK, cancel))

    def test_layout_when_every_attempt_has_line_breaks(self):
        r, _, _ = translate("Close the valve.", lambda p: as_asked(p, "Закрийте\nклапан."))
        self.assertEqual(r.text, "Закрийте клапан.")

    def test_batch_values_are_cleaned_too(self):
        def answer(p):
            b = batch_of(p)
            return json.dumps({k: "10,000, Q1\nУ першому кварталі 10 000 годин" if "Q1" in v
                               else "Звіт" for k, v in b.items()}, ensure_ascii=False)
        r, client, _ = translate("Report\n\nIn Q1: 10,000 hours", answer)
        self.assertEqual(r.text, "Звіт\n\nУ першому кварталі 10,000 годин")
        self.assertEqual(len(client.prompts), 1)


class MeaningTests(unittest.TestCase):
    def test_lost_negation(self):
        for src, out, lost in (
                ("Do not open the valve", "Не відкривайте клапан", False),
                ("Do not open the valve", "Відкрийте клапан", True),
                ("Never bypass the interlock", "Обхід блокування заборонено", False),
                ("without cooling water", "за відсутності води", False),
                ("Pump No. 5 is running", "Насос № 5 працює", False)):
            self.assertEqual(checks.lost_negation(src, out, EN, UK), lost, (src, out))
        self.assertTrue(checks.lost_negation("Не відкривати клапан", "Open the valve", UK, EN))
        self.assertFalse(checks.lost_negation("Недостатній тиск", "Low pressure", UK, EN))
        self.assertFalse(checks.lost_negation("Do not open", "Öffnen", EN, "German"))

    def test_lost_negation_is_repaired_or_reported(self):
        r, client, _ = translate("Do not open the valve.", lambda p: as_asked(
            p, "Не відкривайте клапан.") if batch_of(p) else "Відкрийте клапан.")
        self.assertEqual((r.text, r.warnings), ("Не відкривайте клапан.", []))
        r, _, _ = translate("Do not open the valve.", lambda p: as_asked(p, "Відкрийте клапан."))
        self.assertIn("заперечення", r.warnings[0])

    def test_abbreviations_stay(self):
        def known(text, src, tgt):
            return ["RCS"] if "RCS" in text else []
        lost, kept = "Тиск у першому контурі зріс.", "Тиск у першому контурі (RCS) зріс."
        r, client, _ = translate("The RCS pressure rose.",
                                 lambda p: as_asked(p, kept) if batch_of(p) else lost,
                                 abbreviations=known)
        self.assertEqual((r.text, r.warnings), (kept, []))
        self.assertIn("RCS", client.prompts[1].split("\n\n")[0])
        r, _, _ = translate("The RCS pressure rose.", lambda p: as_asked(p, lost),
                            abbreviations=known)
        self.assertEqual(r.warnings, ["У перекладі немає абревіатур оригіналу: RCS."])


class JsonTests(unittest.TestCase):
    CONFIG = '{\n  "pump": {"speed_rpm": 1500, "on": true},\n  "limits": [12.5, -40, 1e-5]\n}'

    def test_blocks_are_not_sent_to_the_model(self):
        for text in (f"Configuration:\n{self.CONFIG}\nRestart it.",
                     f"Configuration: {self.CONFIG}\nRestart it.",
                     '[{"id": 1, "name": "Main pump"}]\nRestart it.',
                     "```yaml\ntimeout: 0.5\n```\nRestart it.",
                     '"timeout_s": 30,\n"name": "Main pump",\n"pump": {\nRestart it.'):
            with self.subTest(text=text):
                items = segments.split(text)
                self.assertEqual(segments.join(items, {}), text)
                sent = [i.text for i in items if i.translate]
                self.assertEqual(sent[-1], "Restart it.")
                self.assertNotRegex(" ".join(sent), r'[{}"`]|timeout')

    def test_prose_is_still_sent(self):
        for text in ('He said "stop": then left', "See [1] and {braces}", "[Note] text",
                     '"Quoted" text: 5'):
            self.assertEqual([i.text for i in segments.split(text) if i.translate], [text])

    def test_block_is_kept_and_not_localized(self):
        src = f"Configuration:\n{self.CONFIG}"
        r, _, _ = translate(src, lambda p: "Конфігурація:", number_format="target")
        self.assertEqual(r.text, f"Конфігурація:\n{self.CONFIG}")

    def test_inline_object_is_restored(self):
        src = 'Set {"mode": "auto", "p": 15.7} before start-up.'
        for bad in ('{"режим": "авто", "p": 15,7}', '{"mode": "auto", "p": 15,7}'):
            r, _, _ = translate(src, lambda p: as_asked(p, f"Встановіть {bad} перед пуском."),
                                number_format="target")
            self.assertEqual(r.text, 'Встановіть {"mode": "auto", "p": 15.7} перед пуском.')
        r, _, _ = translate(src, lambda p: as_asked(p, "Встановіть режим 15.7 перед пуском."))
        self.assertTrue(any("JSON" in w for w in r.warnings))

    def test_hostile_input_is_cheap(self):
        for text in ('{"a":' * 6000, "[{" * 15000, '{"' * 15000):
            self.assertEqual(literals.json_spans(text), [])


if __name__ == "__main__":
    unittest.main()
