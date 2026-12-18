import os
import threading
import unittest
from unittest.mock import patch

import fitz

import translate_server as server

CORPUS_PDF = os.path.join(os.path.dirname(__file__), "corpus", "steam_generator_datasheet.pdf")


def run_pdf(content):
    events = list(server.translate_pdf_bytes(content, "sheet", "English", "Ukrainian",
                                             threading.Event()))
    errors = [e for e in events if e[0] == "error"]
    done = [e for e in events if e[0] == "done"]
    return errors, done


class PdfCyrillicTests(unittest.TestCase):
    def setUp(self):
        with open(CORPUS_PDF, "rb") as fh:
            self.content = fh.read()

    def test_cyrillic_output_without_system_fonts(self):
        with patch.object(server, "_find_cyrillic_font", return_value=None), \
                patch.object(server, "_translate_unit",
                             side_effect=lambda t, *a: "Парогенератор ї є ґ 17,6 МПа"):
            errors, done = run_pdf(self.content)
        self.assertFalse(errors, errors)
        out = fitz.open(stream=done[0][3], filetype="pdf")
        text = out[0].get_text()
        self.assertIn("Парогенератор ї є ґ", text)
        self.assertNotIn("?????", text)

    def test_clear_error_when_no_cyrillic_font_at_all(self):
        with patch.object(server, "_pdf_font_kwargs", return_value=None):
            errors, done = run_pdf(self.content)
        self.assertTrue(errors)
        self.assertEqual(errors[0][1], "missing_font")
        self.assertIn("кирилицею", server.error_codes.message(errors[0][1]))
        self.assertFalse(done)


if __name__ == "__main__":
    unittest.main()
