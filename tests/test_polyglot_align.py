"""Lost or only joined: the comparison of two explanations."""

import unittest
from collections import Counter

from polyglot_align import Line, compare, latin_marks, seams


def lines(*items):
    return [Line(x, Counter()) if isinstance(x, int) else Line(x[0], Counter(x[1].split()), tuple(x[2:]))
            for x in items]


class CompareTests(unittest.TestCase):
    def test_same_lines(self):
        v = compare(lines(30, 60, 20), lines(31, 63, 21))
        self.assertEqual((v.certain, v.lost, v.split), (True, (), False))

    def test_lost_line_with_a_mark(self):
        v = compare(lines(40, (40, "NDE"), 40), lines(42, 42))
        self.assertTrue(v.certain)
        self.assertEqual(len(v.lost), 1)

    def test_equal_lines_cannot_be_named(self):
        v = compare(lines(40, 40, 40), lines(42, 42))
        self.assertEqual((v.certain, len(v.lost), v.named), (True, 1, False))

    def test_joined_lines(self):
        v = compare(lines(40, 40, 40), lines(42, (86, "", 0.5)))
        self.assertEqual((v.certain, v.lost), (True, ()))

    def test_short_line_next_to_a_long_one_is_uncertain(self):
        v = compare(lines(8, 150), lines((165, "", 0.06)))
        self.assertFalse(v.certain)

    def test_split_line(self):
        v = compare(lines(100, 30), lines(52, 52, 31))
        self.assertEqual((v.lost, v.split), ((), True))

    def test_nothing_or_too_much(self):
        self.assertEqual(compare([], lines(5)).lost, ())
        self.assertEqual(compare(lines(5, 6), []).lost, (0, 1))
        self.assertFalse(compare(lines(*[50] * 300), lines(*[50] * 200)).certain)

    def test_marks_and_seams(self):
        self.assertEqual(latin_marks("The NDE of RCP2s and I&C"), {"NDE", "RCP2", "I&C"})
        self.assertEqual(latin_marks("PERIODIC SAFETY REVIEW"), set())
        self.assertEqual(len(seams("Перший пункт, другий пункт")), 1)
        self.assertEqual(seams("Контроль вібрації обертового обладнання"), ())


if __name__ == "__main__":
    unittest.main()
