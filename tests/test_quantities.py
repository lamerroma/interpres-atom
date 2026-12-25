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
        # another number of the text tells what the comma means
        self.check("Rows 1,234 and 12.5", "Рядки 1 234 і 12,5", "auto")

    def test_units(self):
        for src, out in (("5 m/s", "5 м/с"), ("20 kN", "20 кН"), ("3 mm²", "3 мм2"),
                         ("7 mSv/h", "7 мЗв/год"), ("100 MWh", "100 МВт·год"),
                         ("80 °C", "80 °С"), ("50 %", "50%"), ("16A", "16 А"),
                         ("1500 rpm", "1500 об/хв"), ("2 µSv/h", "2 мкЗв/год")):
            self.check(src, out)

    def test_unit_without_a_number(self):
        """Lab run of PR 25: "m3/h" in a table heading gave a false warning."""
        for src, out in (("m3/h", "м³/год"), ("Flow, m3/h", "Потік, м³/год"), ("Flow (m3/h)", "Потік (м3/год)"),
                         ("m³/h", "м3/год"), ("Area, m2", "Площа, м²"), ("Density, kg/m3", "Густина, кг/м³"),
                         ("Acceleration, m/s2", "Прискорення, м/с²"), ("cm^2", "см²"),
                         ("W/(m2·K)", "Вт/(м²·К)"), ("m3/h or m3/h", "м³/год або м³/год")):
            self.check(src, out)
        self.check("Витрата, м3/год", "Flow, m³/h", "Ukrainian", "English")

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

    def test_unit_without_a_number(self):
        for src, out in (("m3/h", "л/год"), ("Flow, m3/h", "Потік, м³/с"), ("Flow, m3/h", "Потік, м²/год"),
                         ("Flow, m3/h", "Потік"), ("Area, m2", "Площа, м³"), ("Area, m2", "Площа, см²"),
                         ("Density, kg/m3", "Густина, г/м³"), ("W/(m2·K)", "кВт/(м²·К)"),
                         ("m3/h or m3/h", "м³/год"), ("m3/h and m2", "м³/год"),
                         ("Flow 5 m3/h", "Потік 6 м³/год"), ("Flow 5 m3/h", "Потік 5 л/год")):
            self.check(src, out)

    def test_names_that_look_like_units(self):
        """"A2" is a train, "N2" is nitrogen: not square amperes or newtons."""
        for src, out in (("Train A2", "Канал А²"), ("Tank N2", "Бак Н2"), ("Line K3", "Лінія К³"),
                         ("Pump m3-01", "Насос м³-01")):
            self.check(src, out)

    def test_ambiguous_comma_is_reported_not_hidden(self):
        self.check("Mass 1,234 kg", "Маса 1 234 кг", "auto")
        self.check("Mass 1,234 kg", "Маса 1.234 кг", "auto")


class NotationTests(unittest.TestCase):
    """The document keeps the spelling, but the reader must be told that it
    means another value in the other language."""

    def check(self, src, out, shown, lang_from="English", lang_to="Ukrainian"):
        with self.subTest(src=src, out=out):
            issues = compare(src, out, lang_from, lang_to)
            self.assertEqual([str(n) for n in issues.notation], shown)
            self.assertEqual((issues.missing, issues.extra, issues.units), ([], [], []))
            self.assertEqual(bool(number_warnings([issues])), bool(shown))
            self.assertEqual(issues.count, 0)            # a retry could not improve it

    def test_audit_case(self):
        """PR #17 audit: 1234 MPa in English, 1.234 MPa in Ukrainian."""
        self.check("Pressure 1,234 MPa", "Тиск 1,234 МПа", ["1,234 (1234 → 1.234)"])
        self.check("1,234 MPa", "1,234 МПа", ["1,234 (1234 → 1.234)"])
        self.check("Тиск 1,234 МПа", "Pressure 1,234 MPa", ["1,234 (1.234 → 1234)"],
                   "Ukrainian", "English")

    def test_unknown_source_language(self):
        self.check("Mass 1,234 kg", "Маса 1,234 кг", ["1,234 (1234 або 1.234 → 1.234)"], "auto")
        self.check("Mass 1,234 and 12.5", "Маса 1,234 і 12.5",
                   ["1,234 (1234 → 1234 або 1.234)"], "auto")

    def test_evidence_against_the_language_is_ambiguous(self):
        """12.5 in a Ukrainian text does not turn 1,234 into 1234."""
        self.check("Mass 1,234 kg, 12.5 MPa", "Маса 1,234 кг, 12.5 МПа",
                   ["1,234 (1234 → 1234 або 1.234)"])

    def test_every_number_is_listed(self):
        self.check("1,234 kg and 5,678 kg", "1,234 кг і 5,678 кг",
                   ["1,234 (1234 → 1.234)", "5,678 (5678 → 5.678)"])
        issues = compare("1,234 kg and 5 kg", "1,234 кг і 6 кг", "English", "Ukrainian")
        self.assertEqual((issues.missing, issues.extra, len(issues.notation)), (["5"], ["6"], 1))

    def test_unambiguous_spellings(self):
        for n in ("1 234", "12.5", "1,234,567", "1,234.5", "12,5", "0,125", "1234"):
            self.check(f"Mass {n} kg", f"Маса {n} кг", [])
        self.check("Маса 1,234 кг", "Маса 1,234 кг", [], "Ukrainian", "Ukrainian")


class UnitTests(unittest.TestCase):
    def units(self, src, out, lang_from="English", lang_to="Ukrainian"):
        return compare(src, out, lang_from, lang_to).units

    def test_lost_unit(self):
        """PR #17 audit: "12 MPa" → "12" gave no warning."""
        self.assertEqual(self.units("12 MPa", "12"), ["12 MPa → без одиниці"])
        self.assertEqual(self.units("Pressure 12.5 MPa", "Тиск 12,5"),
                         ["12.5 MPa → без одиниці"])
        self.assertEqual(self.units("50 % load", "навантаження 50"), ["50 % → без одиниці"])
        self.assertEqual(self.units("1,234 MPa", "1,234"), ["1,234 MPa → без одиниці"])
        self.assertEqual(self.units("Тиск 12 МПа", "Pressure 12", "Ukrainian", "English"),
                         ["12 MPa → без одиниці"])
        self.assertEqual(self.units("12 MPa and 5 mm", "12 і 5 мм"), ["12 MPa → без одиниці"])
        self.assertEqual(self.units("12 MPa or 12 MPa", "12 МПа або 12"),
                         ["12 MPa → без одиниці"])
        warnings = number_warnings([compare("12 MPa", "12", "English", "Ukrainian")])
        self.assertEqual(warnings, ["Перевірте одиниці вимірювання: 12 MPa → без одиниці."])

    def test_added_unit(self):
        self.assertEqual(self.units("Pressure 12", "Тиск 12 МПа"), ["12 → MPa"])

    def test_units_in_words(self):
        for src, out in (("12 MPa", "12 мегапаскалів"), ("50 %", "50 відсотків"),
                         ("50 percent", "50 %"), ("5 h", "5 годин"), ("80 °C", "80 градусів"),
                         ("80 degrees Celsius", "80 °C"), ("5 m pipe", "5-метрова труба"),
                         ("a 5-ton crane", "5-тонний кран"), ("5 cubic meters per hour", "5 м3/год"),
                         ("5 m3/h", "5 кубічних метрів на годину"), ("20 kW", "20 кіловат"),
                         ("1500 rpm", "1500 обертів за хвилину"), ("5 mm", "5-ти міліметрів"),
                         ("5 m2", "5 кв. м"), ("12 MPa", "12 МPa")):
            with self.subTest(src=src, out=out):
                self.assertEqual(self.units(src, out), [])
        self.assertEqual(self.units("12 MPa", "12 кілопаскалів"), ["12 MPa → kPa"])

    def test_unit_of_a_range(self):
        for src, out in (("5 MPa to 10 MPa", "від 5 до 10 МПа"), ("5-10 MPa", "5 МПа – 10 МПа"),
                         ("5, 6 and 7 mm", "5 мм, 6 мм і 7 мм"), ("3 mm x 5 mm", "3×5 мм")):
            with self.subTest(src=src, out=out):
                self.assertEqual(self.units(src, out), [])
        self.assertEqual(len(self.units("5-10 MPa", "5–10")), 1)

    def test_no_false_alarms(self):
        for src, out in (("12 pumps", "12 насосів"), ("Section 5", "Розділ 5"),
                         ("at 5 o'clock", "о 5 годині"), ("24 VDC", "24 В постійного струму"),
                         ("12 inches", "12 дюймів"), ("Unit 3", "Енергоблок 3")):
            with self.subTest(src=src, out=out):
                self.assertEqual(self.units(src, out), [])


if __name__ == "__main__":
    unittest.main()
