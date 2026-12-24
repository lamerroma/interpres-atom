"""Line boundaries of a Polyglot translation (polyglot_layout)."""

import json
import os
import re
import unittest

import polyglot_layout as pl

with open(os.path.join(os.path.dirname(__file__), "corpus", "polyglot_report.json"),
          encoding="utf-8") as fh:
    ROWS = json.load(fh)


def report(lang):
    return "".join("\n" * (r["before"] + 1) + r["lead"] + r[lang] for r in ROWS).strip()


SOURCE, REFERENCE = report("en"), report("uk")
# what TranslateGemma does: every blank line and indentation is gone
FLAT = re.sub(r"\n\s*", "\n", REFERENCE)


def restore(source, text, status="ok"):
    return pl.restore(source, [{"source": source.strip(), "text": text, "status": status}], "en", "uk")


def words(text):
    return re.findall(r"\w+", text)


class RestoreTests(unittest.TestCase):
    def test_blank_lines_headings_and_lists_come_back(self):
        layout = restore(SOURCE, FLAT)
        self.assertEqual(layout.text, REFERENCE)
        self.assertEqual((layout.paragraphs, layout.model_paragraphs, layout.result_paragraphs),
                         (28, 1, 28))
        self.assertTrue(all(u.matched for u in layout.units))

    def test_a_good_translation_is_not_touched(self):
        layout = restore(SOURCE, REFERENCE)
        self.assertEqual((layout.text, layout.restored), (REFERENCE, 0))

    def test_bullets(self):
        text = restore("Parts:\n- pump\n  • valve\n1. motor\n2. fan",
                       "Частини:\nнасос\n* клапан\n1. двигун\n2. вентилятор").text
        self.assertEqual(text, "Частини:\n- насос\n  • клапан\n1. двигун\n2. вентилятор")

    def test_blank_lines_of_any_number_and_outer_space(self):
        source = "\n First paragraph.\n\n\n\nSecond paragraph.\n \nThird one.\n\n"
        self.assertEqual(restore(source, "Перший абзац.\nДругий абзац.\nТретій.").text,
                         "\n Перший абзац.\n\n\n\nДругий абзац.\n \nТретій.\n\n")

    def test_wrapped_source_lines(self):
        line = "The pump shall be stopped before the maintenance starts and"
        source = f"{line}\nthe valve shall be closed.\n\n{line}\nthe drain shall be opened."
        layout = restore(source, "Насос слід зупинити, клапан слід закрити до початку робіт.\n"
                                 "Насос слід зупинити, дренаж слід відкрити до початку робіт.")
        self.assertEqual(layout.result_paragraphs, 2)
        self.assertTrue(all(u.matched for u in layout.units))

    def test_joined_lines_are_reported_and_the_rest_is_restored(self):
        layout = restore(SOURCE, FLAT.replace(";\n- ", "; "))
        self.assertEqual(layout.result_paragraphs, 28)
        self.assertEqual([u.paragraph for u in layout.units if not u.matched], [9])

    def test_a_joined_line_is_not_split_but_the_gaps_are_right(self):
        source = "The pump runs.\n\nThe valve is open.\n\nThe tank is full."
        text = "Насос працює. Клапан відкрито.\nБак повний."
        layout = restore(source, text)
        self.assertEqual((layout.text, layout.restored), ("Насос працює. Клапан відкрито.\n\nБак повний.", 1))
        self.assertFalse(layout.units[0].matched)
        # different gaps: it is not known which one belongs here
        mixed = source.replace("\n\nThe tank", "\nThe tank")
        self.assertEqual((restore(mixed, text).text, restore(mixed, text).restored), (text, 0))

    def test_same_number_of_lines_but_shifted(self):
        """Two lines joined and another one split: the figures give it away."""
        source = ("Pump 101 is stopped.\n\nPump 202 is running.\n\n"
                  "Pump 303 is in reserve. It starts within 40 s.")
        text = "Насос 101 зупинено. Насос 202 працює.\nНасос 303 у резерві.\nВін запускається за 40 с."
        self.assertEqual(restore(source, text).text, text)

    def test_words_are_never_changed(self):
        for text in (FLAT, FLAT.replace("\n", " "), FLAT[:900], FLAT.replace("становила", "\n"),
                     "\n".join(reversed(FLAT.split("\n"))), FLAT + "\n" + FLAT):
            with self.subTest(text[:40]):
                self.assertEqual(words(restore(SOURCE, text).text), words(text))

    def test_parts_are_joined_as_in_the_source(self):
        source = "One.  Two is long.\n  Three.\n\n\nFour.\n"
        parts = [{"source": s, "text": t, "status": "ok"} for s, t in
                 (("One.", "Один."), ("Two is long.", "Два довгий."), ("Three.", "Три."),
                  ("Four.", "Чотири."))]
        layout = pl.restore(source, parts, "en", "uk")
        self.assertEqual(layout.text, "Один.  Два довгий.\n  Три.\n\n\nЧотири.\n")
        self.assertEqual([u.paragraph for u in layout.units], [1, 1, 1, 2])
        with self.assertRaises(ValueError):
            pl.restore(source, parts[:-1], "en", "uk")

    def test_part_left_in_the_source_language(self):
        source = "One.\n\nTwo."
        layout = pl.restore(source, [{"source": "One.", "text": "Один.", "status": "ok"},
                                     {"source": "Two.", "text": "Two.", "status": "cut"}], "en", "uk")
        self.assertEqual(layout.text, "Один.\n\nTwo.")
        self.assertEqual([u.failed for u in layout.units], ["", "cut"])

    def test_inspect_changes_nothing(self):
        layout = pl.inspect(SOURCE, FLAT, "en", "uk")
        self.assertEqual((layout.text, layout.model_paragraphs, layout.result_paragraphs),
                         (FLAT, 1, 1))


if __name__ == "__main__":
    unittest.main()
