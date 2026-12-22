"""Number and unit comparison: spelling differences are not issues, real
changes always are."""
import unittest

from text_adapter.checks import compare
from text_adapter.engine import number_warnings


class SameValueTests(unittest.TestCase):
    def check(self, src, out, lang_from="English", lang_to="Ukrainian"):
        with self.subTest(src=src, out=out):
            issues = compare(src, out, lang_from, lang_to)
            self.assertFalse(issues, issues)

    def test_lab_false_warnings(self):
        """The spellings that gave false warnings in the lab run of PR #11."""
        for out in ("Витрата 1 234 м3/год, витік 0.35 л/год, тиск 12.5 МПа",
                    "Витрата 1234 м³/год, витік 0,35 л/год, тиск 12,5 МПа",
                    "Витрата 1\u00a0234 м3/год, витік 0,35 л/год, тиск 12,5\u00a0МПа",
                    "Витрата 1\u202f234 м3/год, витік 0,35 л/год, тиск 12,5\u2009МПа"):
            self.check("Flow 1 234 m3/h, leak rate 0.35 l/h, pressure 12.5 MPa", out)

    def test_separators(self):
        self.check("Mass 1,234 kg", "Маса 1 234 кг")                  # English thousands
        self.check("Mass 1,234,567 kg", "Маса 1 234 567 кг")
        self.check("Mass 1,234.5 kg", "Маса 1 234,5 кг")
        self.check("Mass 1,234.5 kg", "Маса 1.234,5 кг")
        self.check("Маса 1,234 кг", "Mass 1.234 kg", "Ukrainian", "English")
        self.check("Маса 1,234 кг", "Mass 1,234 kg", "Ukrainian", "English")   # as in source
        # another number of the text tells what the comma means
        self.check("Rows 1,234 and 12.5", "Рядки 1 234 і 12,5", "auto")

    def test_units(self):
        for src, out in (("5 m/s", "5 м/с"), ("20 kN", "20 кН"), ("3 mm²", "3 мм2"),
                         ("7 mSv/h", "7 мЗв/год"), ("100 MWh", "100 МВт·год"),
                         ("80 °C", "80 °С"), ("50 %", "50%"), ("16A", "16 А"),
                         ("1500 rpm", "1500 об/хв"), ("2 µSv/h", "2 мкЗв/год")):
            self.check(src, out)

    def test_signs_and_ranges(self):
        self.check("From -40 °C", "Від −40 °C")
        self.check("From -40 °C", "Від мінус 40 °C")
        self.check("Range 5-10 mm", "Діапазон 5–10 мм")
        self.check("The quantity is 5", "Кількість – 5")
        self.check("Tolerance ±0.5 mm", "Допуск +/-0,5 мм")


class RealChangeTests(unittest.TestCase):
    def check(self, src, out, lang_from="English", lang_to="Ukrainian"):
        with self.subTest(src=src, out=out):
            issues = compare(src, out, lang_from, lang_to)
            self.assertTrue(issues.count, issues)
            self.assertTrue(number_warnings([issues]))

    def test_value(self):
        self.check("Pressure 12.5 MPa", "Тиск 125 МПа")
        self.check("Pressure 12.5 MPa", "Тиск 1,25 МПа")
        self.check("Flow 1 234 m3/h", "Витрата 1 243 м3/год")
        self.check("Flow 1 234 m3/h", "Витрата 1,234 м3/год")
        self.check("Gap 1.234 mm", "Зазор 1234 мм")
        self.check("Gap 1.234 mm", "Зазор 1 234 мм")
        self.check("Mass 1,234 kg", "Маса 1.234 кг")
        self.check("Leak rate 0.35 l/h", "Швидкість витоку, л/год")

    def test_precision_sign_and_code(self):
        self.check("Limit 0.350 mm", "Межа 0,35 мм")
        self.check("From -40 °C", "Від 40 °C")
        self.check("Tolerance ±0.5 mm", "Допуск 0,5 мм")
        self.check("Tag 0012", "Позначка 12")
        self.check("Date 14.03.2025", "Дата 14.03.2026")

    def test_unit(self):
        for src, out in (("12.5 MPa", "12,5 кПа"), ("5 mm", "5 см"), ("5 m2", "5 м3"),
                         ("5 mSv/h", "5 мкЗв/год"), ("5 g", "5 год"), ("80 °C", "80 K"),
                         ("5 kW", "5 кВт·год")):
            self.check(src, out)
        warning = number_warnings([compare("12.5 MPa", "12,5 кПа")])
        self.assertEqual(warning, ["Перевірте одиниці вимірювання: 12.5 MPa → kPa."])

    def test_ambiguous_comma_is_reported_not_hidden(self):
        self.check("Mass 1,234 kg", "Маса 1 234 кг", "auto")
        self.check("Mass 1,234 kg", "Маса 1.234 кг", "auto")
        self.assertFalse(compare("Mass 1,234 kg", "Маса 1,234 кг", "auto", "Ukrainian"))


if __name__ == "__main__":
    unittest.main()
