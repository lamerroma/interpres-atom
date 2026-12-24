"""Defects of the laboratory test of PR #23 with Hy-MT3 (2026-12): 5.75 became
6.00, item 46 with the id W-046 was lost, a foreign heading stood in its place.

A document with such damage keeps the source text there and is never reported
as a finished translation.  Synthetic texts, simulated engine.
"""

import io
import unittest

from openpyxl import Workbook
from pptx import Presentation

from adapters import integrity, ooxml_merge
from tests.integration.office_checks import docx_paragraphs, pptx_paragraphs, xlsx_texts
from tests.test_docx_merge import document, run, translate
from tests.test_ooxml_merge import translated

EN_UK = ("English", "Ukrainian")
W45 = "W-045. Check the gate valve on the feedwater line before start-up."
W46 = "W-046. The relief valve shall open at the set pressure and close without leakage."
W47 = "W-047. Record the results in the log."
GAP = "The minimum wall thickness is 5.75 mm."
UK = {W45: "W-045. Перед пуском перевірити засувку на лінії живильної води.",
      W46: "5. Вимоги до персоналу",                         # a heading from elsewhere
      W47: "W-047. Записати результати в журнал.",
      GAP: "Мінімальна товщина стінки становить 6.00 мм."}
RESULT = [UK[W45], W46, UK[W47], GAP]


class DamageTests(unittest.TestCase):
    def test_confirmed(self):
        for src, out, what in (
                (GAP, UK[GAP], "5.75 → 6.00"),
                (W46, UK[W46], "W-046"),
                (W46, W46.replace("046", "047"), "W-046"),
                ("46. Close the valve.", "Вимоги до персоналу", "46"),
                ("Install 3 pumps.", "Встановити 5 насосів.", "3 → 5"),
                ("At -5 °C only.", "Лише за 5 °C.", "-5 → 5"),
                ("Set to 150 bar.", "Встановити потрібний тиск.", "150"),
                ("Pump 1RL21AA001 runs.", "Насос працює.", "1RL21AA001"),
                ("Limit 12.5 MPa.", "Межа 12.5 кПа.", "kPa")):
            with self.subTest(src=src, out=out):
                self.assertIn(what, integrity.damage(src, out, EN_UK) or "")

    def test_other_ways_to_say_the_same_are_not_damage(self):
        for src, out in (
                ("Flow 1 234 m3/h at 0.35 MPa.", "Витрата 1234 м3/год за 0,35 МПа."),
                ("Two of 3 pumps run.", "Працюють 2 з трьох насосів."),
                ("Install 2 pumps.", "Встановити два насоси."),
                ("Inspect every 24 hours.", "Перевіряти щодоби."),
                ("Dated 05/12/2024.", "Від 05.12.2024."),
                ("Dated 2024-12-05.", "Від 05.12.2024."),
                ("Leak rate 1.5E-05 mbar.", "Витік 1,5×10⁻⁵ мбар."),
                ("See IEC 61508.", "Див. МЕК 61508."),
                ("A 3-way valve.", "Триходовий клапан."),
                ("Pipe DN 300.", "Труба діаметром 300."),
                ("About 5 million cycles.", "Близько 5 000 000 циклів."),
                ("Factor 3.0 applies.", "Застосовується коефіцієнт 3."),
                ("Tag W-046.", "Позначка W-046."),
                ("No figures here.", "Тут немає чисел.")):
            with self.subTest(src=src, out=out):
                self.assertIsNone(integrity.damage(src, out, EN_UK))

    def test_source_language_left_in_place(self):
        self.assertTrue(integrity.untranslated(W47, W47, "Ukrainian"))
        self.assertFalse(integrity.untranslated("Siemens Energy Global GmbH", "Siemens Energy Global GmbH",
                                                "Ukrainian"))
        self.assertFalse(integrity.untranslated(W47, W47, "German"))


class DocumentTests(unittest.TestCase):
    def verify(self, result, texts):
        self.assertEqual(texts, RESULT)
        self.assertEqual(result.status, "partial")
        said = " ".join(result.warnings)
        for words in ("W-046", "5.75 → 6.00", "ОРИГІНАЛУ", "фрагментів: 2"):
            self.assertIn(words, said)

    def test_docx(self):
        res = translate(document(*map(run, UK)), UK)
        self.verify(res, docx_paragraphs(res.data))

    def test_xlsx(self):
        book = Workbook()
        for text in UK:
            book.active.append([text])
        buf = io.BytesIO()
        book.save(buf)
        # openpyxl writes the shared strings that Excel would write
        res = translated(buf.getvalue(), "xlsx", UK.get)
        cells = xlsx_texts(res.data)
        self.verify(res, [cells[f"Sheet!A{n}"] for n in range(1, 5)])

    def test_pptx(self):
        prs = Presentation()
        frame = prs.slides.add_slide(prs.slide_layouts[6]).shapes.add_textbox(0, 0, 100, 100).text_frame
        for n, text in enumerate(UK):
            (frame.paragraphs[0] if n == 0 else frame.add_paragraph()).add_run().text = text
        buf = io.BytesIO()
        prs.save(buf)
        res = translated(buf.getvalue(), "pptx", UK.get)
        self.verify(res, pptx_paragraphs(res.data))

    def one(self, *pairs):
        return translate(document(*(run(s) for s, _ in pairs)), dict(pairs))

    def test_good_translation_is_complete(self):
        res = self.one((W45, UK[W45]), (W47, UK[W47]))
        self.assertEqual((res.status, res.warnings), ("complete", ()))

    def test_lost_text_without_numbers_is_doubtful(self):
        heading = ("Staff requirements", "Вимоги до персоналу")
        item = "The operator shall close the valve by hand."
        res = self.one(heading, (item, heading[1]))
        self.assertEqual(res.status, "check")
        self.assertIn("«The operator", res.warnings[0])

    def test_empty_and_untranslated_texts_are_partial(self):
        for answer in ("", W47):
            res = self.one((W45, UK[W45]), (W47, answer))
            self.assertEqual((res.status, res.lost), ("partial", 1))

    def test_bold_id_before_the_lost_text(self):
        """The id is a segment of its own and cannot get lost."""
        text = "Leak tightness of 0.35 l/h shall be shown."
        res = translate(document(run("W-046 ", "<w:b/>") + run(text)),
                        {"W-046 " + text: "Вимоги", text: "Вимоги"})
        self.assertEqual(docx_paragraphs(res.data), ["W-046 " + text])
        self.assertEqual(res.status, "partial")


if __name__ == "__main__":
    unittest.main()
