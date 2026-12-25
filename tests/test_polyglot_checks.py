"""Checks of numbers, units, designations, abbreviations and completeness."""

import re
import unittest

import polyglot_checks as pc
import polyglot_glossary as pg
import polyglot_layout as pl
import translate_server as server
from polyglot_glossary import SHARED, Term
from tests.test_polyglot_layout import FLAT, REFERENCE, SOURCE

REFERENCE_TERMS = pg.combine([], pg.load_npp(),
                             [Term(e.en, e.uk, origin=SHARED) for e in server.GLOSSARY.entries],
                             "en", "uk")


def review(source, text, status="ok", terms=REFERENCE_TERMS, lang_from="en", lang_to="uk"):
    layout = pl.restore(source, [{"source": source.strip(), "text": text, "status": status}],
                        lang_from, lang_to, terms)
    return pc.review(layout, lang_from, lang_to, terms)


class Case(unittest.TestCase):
    def silent(self, pairs, **kw):
        for source, text in pairs:
            with self.subTest(f"{source} | {text}"):
                r = review(source, text, **kw)
                self.assertEqual((r.status, r.warnings, r.checks), (pc.COMPLETE, [], []))

    def reports(self, kind, pairs, **kw):
        for source, text, *expected in pairs:
            with self.subTest(f"{source} | {text}"):
                r = review(source, text, **kw)
                found = [c["text"] for c in r.checks if c["kind"] == kind]
                self.assertTrue(found, r)
                for part in expected:
                    self.assertIn(part, " ".join(found))
                self.assertNotEqual(r.status, pc.COMPLETE)


class NumberTests(Case):
    def test_unit_without_a_number(self):
        self.silent([("Flow, m3/h", "Витрата, м³/год"), ("Flow, m³/h", "Витрата, м3/год"),
                     ("Area in m2, 5 pumps", "Площа в м², 5 насосів")])
        self.reports("numbers", [("Flow, m3/h", "Витрата, л/год"), ("Area, m2", "Площа, м³")])
        self.reports("units", [("5 m3/h and 6 l/h", "5 л/год і 6 м³/год")])

    def test_equal_values(self):
        self.silent([
            ("Pressure 15.7 MPa", "Тиск 15,7 МПа"),
            ("3,000 pumps", "3 000 насосів"), ("3,000 pumps", "3\u00a0000 насосів"),
            ("3,000 pumps", "3000 насосів"), ("3000 pumps", "3 000 насосів"),
            ("a value of -0.096", "значення -0,096"), ("a value of -0.096", "значення −0,096"),
            ("a tolerance of ±0.025", "допуск ±0,025"), ("+/-0.025 mm", "±0,025 мм"),
            ("2.5–3.8 m", "2,5–3,8 м"), ("from 2.5 to 3.8 kV", "від 2,5 до 3,8 кВ"),
            ("-5 to -3 °C", "від -5 до -3 °C"),
            ("a 48-hour test", "48-годинне випробування"),
            ("a 48-hour test", "випробування тривалістю 48 годин"),
            ("3-out-of-4 and 2-out-of-4 logic", "логіка 3 з 4 та 2 з 4"),
            ("3 out of 4 channels", "3 з 4 каналів"),
            ("1.5% and 15 percent", "1,5 % та 15 відсотків"),
            ("1,250.5 kg", "1 250,5 кг"), ("5, 5, 5 and 7", "5, 5, 5 та 7"),
            ("10⁻⁶ per year, 1.0E-05", "10^-6 на рік, 1,0×10⁻⁵"),
            ("2026-12-23 at 10:30", "23.12.2026 о 10:30"),
        ])

    def test_changed_lost_and_added_values(self):
        self.reports("numbers", [
            ("15.7 MPa", "15,9 МПа", "15.7 → 15,9"), ("15.7 MPa", "157 МПа"),
            ("3,000 pumps", "3,0 насосів"), ("3,000 pumps", "300 насосів"),
            ("-0.096", "0,096"), ("±0.025", "0,025"), ("±0.025", "-0,025"),
            ("2.5–3.8", "2,5–3,6", "3.8 → 3,6"), ("2.5–3.8", "2,5", "немає 3.8"),
            ("5, 5 and 5 pumps", "5 та 5 насосів", "немає 5"), ("7 pumps", "7 насосів і 7", "зайве 7"),
            ("a 48-hour test", "24-годинне випробування"), ("3-out-of-4", "2 з 4"),
            ("10⁻⁶ per year", "10⁻⁵ на рік"), ("2026-12-23", "24.12.2026"),
            ("Address 192.168.10.25", "Адреса 192.168.10.52"),
        ])

    def test_ambiguous_notation_is_reported_not_corrected(self):
        self.reports("numbers", [("3,000 pumps", "3,000 насосів", "неоднозначний запис")])

    def test_loss_in_one_paragraph_is_not_hidden_by_another(self):
        self.reports("numbers", [("Use 5 pumps today.\n\nUse the spare pumps at once.\n\nWait.\n\n"
                                  "Call.\n\nStop the 7 fans.",
                                  "Сьогодні використати насоси.\nВикористати запасні насоси.\nЧекати.\n"
                                  "Зателефонувати.\nЗупинити 7 вентиляторів і 5.",
                                  "абзац 1: немає 5", "абзац 5: зайве 5")])


class UnitTests(Case):
    def test_localised(self):
        self.silent([("7 MPa, 6.6 kV, 50 Hz, 7.1 mm/s, 1000 MW, 20 ms",
                      "7 МПа, 6,6 кВ, 50 Гц, 7,1 мм/с, 1000 МВт, 20 мс"),
                     ("12.5MPa", "12,5 МПа"), ("a 100-MW unit", "блок 100 МВт"),
                     ("a flow of 5 m3/h", "витрата 5 м³/год")])

    def test_changed_or_lost(self):
        self.reports("units", [("12 MPa", "12 кПа", "MPa → kPa"), ("20 ms", "20 с"),
                               ("7.1 mm/s", "7,1 м/с"), ("12 MPa at the inlet", "12 на вході", "без одиниці")])


class DesignationTests(Case):
    def test_kept(self):
        self.silent([
            ("Section 4.2.1", "Розділ 4.2.1"), ("See Sections 7.3 and 7.4.", "Див. розділи 7.3 та 7.4."),
            ("7.3 Limits", "7.3 Обмеження"), ("version 2.4", "версія 2.4"),
            ("NP 306.2.141-08, TS-2026/04, RCP-2", "NP 306.2.141-08, TS-2026/04, RCP-2"),
            ("ENG-2026/12-084 and IEC 61508", "ENG-2026/12-084 та IEC 61508"),
            ("7.3 MPa at the inlet", "7,3 МПа на вході"),
        ])

    def test_changed(self):
        self.reports("designations", [
            ("Section 7.3", "Розділ 7,3", "7.3"), ("7.3 Limits", "7,3 Обмеження"),
            ("version 2.4", "версія 2,4"), ("NP 306.2.141-08", "НП 306.2.141-08"),
            ("NP 306.2.141-08", "NP 306.2.141-09"), ("TS-2026/04", "TS-2026/05", "TS-2026/04 → TS-2026/05"),
            ("RCP-2 runs", "RCP-3 працює", "RCP-2 → RCP-3"), ("RCP-2 runs", "насос працює", "RCP-2"),
            ("ENG-2026/12-084", "ENG-2026/12"),
            ("Valve MOV-12", "Клапан \u041cOV-12", "схожі на вигляд"),       # Cyrillic М
        ])
        self.reports("numbers", [("Section 4.2.1", "Розділ 4,2,1"), ("Section 4.2.1", "Розділ 4.2.2")])


class AbbreviationTests(Case):
    def test_headings_in_capitals(self):
        self.silent([
            ("EXECUTIVE SUMMARY", "КОРОТКИЙ ОГЛЯД"),
            ("PERIODIC SAFETY REVIEW", "ПЕРІОДИЧНА ПЕРЕОЦІНКА БЕЗПЕКИ"),
            ("ENGINEERING REPORT", "ІНЖЕНЕРНИЙ ЗВІТ"), ("QUALITY ASSURANCE", "ЗАБЕЗПЕЧЕННЯ ЯКОСТІ"),
            ("1. SCOPE", "1. СФЕРА"), ("4.2 WATER AND FUEL", "4.2 ВОДА Й ПАЛИВО"),
            ("PART II", "ЧАСТИНА II"), ("Do NOT open it. WARNING: hot", "НЕ відкривати. УВАГА: гаряче"),
        ])

    def test_kept_or_translated_by_the_glossary(self):
        self.silent([
            ("Both EDGs and the RCPs run.", "Обидва EDG та RCP працюють."),
            ("One EDG", "Один EDG-и"), ("RCS and ECCS", "перший контур і САОЗ"),
            ("The ECCS (RCS side)", "САОЗ (з боку системи теплоносія реактора)"),
            ("Both MSIVs closed", "Обидва головні парові відсічні клапани закрито"),
            # lab run of PR 25: the full term of the glossary stands for "MSIV"
            ("The main steam isolation valve (MSIV) shall close within 5 seconds.",
             "Головний паровий відсічний клапан має закритися протягом 5 секунд."),
            ("I&C and NDE", "I&C та NDE"), ("I&amp;C cabinets", "Шафи I&C"),
            ("LOCA, PSR, RTO, RPO, MFA, RBAC, SIEM", "LOCA, PSR, RTO, RPO, MFA, RBAC, SIEM"),
        ])

    def test_lost(self):
        self.reports("abbreviations", [
            ("The EDG failed", "Дизель відмовив", "EDG"), ("REVIEW OF RCS AND LOCA", "ОГЛЯД", "RCS", "LOCA"),
            ("Both EDGs", "Обидва дизелі", "EDG"), ("The I&C cabinets", "Шафи", "I&C"),
            ("The MFA, the RBAC", "Захист", "MFA", "RBAC"),
            ("The ZQX (Zone Quality Index) fell", "Індекс знизився", "ZQX"),       # unknown to us
        ])

    def test_unconfirmed_and_contradictory(self):
        self.reports("abbreviations", [
            ("The NPP is safe", "АЕС безпечна", "NPP → АЕС", "не підтверджує"),
            ("The RCS is hot", "САОЗ гаряча", "RCS → САОЗ", "у глосарії це ECCS"),
            ("The pump is hot", "Насос САОЗ гарячий", "немає в оригіналі"),
        ])

    def test_own_glossary_counts(self):
        self.silent([("The NPP is safe", "АЕС безпечна")], terms=[Term("NPP", "АЕС")])

    def test_mentions_are_collected(self):
        r = review("The EDG runs.\n\nThe EDG stops.\n\nThe EDG is hot.",
                   "Дизель працює.\nEDG зупиняється.\nДизель гарячий.")
        self.assertEqual([c["text"] for c in r.checks],
                         ["EDG: немає ні позначення, ні відповідника з глосарія (абзаци 1, 3; усього в 3)"])


class CompletenessTests(Case):
    def test_reference_translation_has_no_remarks(self):
        for text in (REFERENCE, FLAT):
            self.silent([(SOURCE, text)])

    def status(self, source, text, **kw):
        r = review(source, text, **kw)
        return r.status, " ".join(r.warnings)

    def test_lost_blank_lines_are_not_lost_content(self):
        source = "The pump runs.\n\nThe valve is open.\n\nThe tank is full."
        status, text = self.status(source, "Насос працює. Клапан відкрито.\nБак повний.")
        self.assertEqual(status, pc.CHECK)
        self.assertIn("об'єднала", text)
        self.assertNotIn("пропущено", text)

    def test_lost_paragraph(self):
        line = "Температура теплоносія на вході в активну зону становила 288,5 °C з допуском ±0,025 °C.\n"
        self.assertIn(line, FLAT)
        status, text = self.status(SOURCE, FLAT.replace(line, ""))
        self.assertEqual(status, pc.PARTIAL)
        self.assertIn("абзац 13", text)

    def test_model_stopped_after_the_first_paragraphs(self):
        status, text = self.status(SOURCE.split("4. EQ")[0], "\n".join(FLAT.split("\n")[:6]))
        self.assertEqual(status, pc.PARTIAL)
        self.assertIn("Переклад неповний", text)
        source = "\n\n".join(["The pump is stopped and the valve is closed by the operator."] * 6)
        self.assertEqual(self.status(source, "Насос зупинено, а клапан закрито оператором.")[0], pc.PARTIAL)

    def test_text_that_breaks_off(self):
        source = "The pump shall be stopped before maintenance, and the valve shall be closed by the operator."
        for text in ("Насос слід зупинити до обслуговування, а", "Насос слід зупинити",
                     "Насос слід зупинити до обслуговування, а клапан має бути закрито,"):
            status, warning = self.status(source, text)
            self.assertEqual(status, pc.PARTIAL, text)
            self.assertIn("обривається", warning)
        # only the full stop is missing
        self.silent([(source, "Насос слід зупинити до обслуговування, а оператор має закрити клапан")])

    def test_suspicion_of_an_omission(self):
        status, text = self.status("The pump shall be stopped. The valve shall be closed. The tank shall "
                                   "be drained. The operator shall report it.", "Насос слід зупинити.")
        self.assertEqual(status, pc.CHECK)
        self.assertIn("пропущено зміст", text)

    def test_failed_part(self):
        for reason in ("cut", "empty"):
            status, text = self.status("The pump runs.", "The pump runs.", status=reason)
            self.assertEqual(status, pc.PARTIAL)
            self.assertIn("ОРИГІНАЛ", text)

    def test_untranslated_and_repeated(self):
        source = "The pump runs today.\n\nThe main feedwater valve was closed by the operator."
        self.assertIn("без перекладу", self.status(
            source, "Насос працює.\nThe main feedwater valve was closed by the operator.")[1])
        line = "Клапан живильної води закрив оператор станції."
        self.assertIn("повторила", self.status(source, f"Насос працює.\n{line}\n{line}")[1])

    def test_the_list_is_limited(self):
        r = review("\n".join(f"Pump {i} costs {i + 500}." for i in range(100, 200)),
                   "\n".join("Насос." for _ in range(100)))
        self.assertEqual(len(r.checks), pc.MAX_CHECKS + 1)
        self.assertEqual(r.checks[-1]["kind"], "more")


NDE_LIST = (
    ("The maintenance programme includes the following activities:",
     "Програма технічного обслуговування включає такі роботи:"),
    ("Visual inspection of accessible surfaces", "Візуальний огляд доступних поверхонь"),
    ("Non-Destructive Examination (NDE)", "Неруйнівний контроль (НК)"),
    ("Vibration monitoring of rotating equipment", "Контроль вібрації обертового обладнання"),
    ("Lubricating oil analysis", "Аналіз мастила"),
    ("Functional testing of interlocks", "Функціональні випробування блокувань"),
    ("Thermal imaging of electrical connections", "Тепловізійний контроль електричних з'єднань"),
    ("The results are recorded in the plant database and reviewed by the engineering department every month.",
     "Результати заносять до бази даних станції, і їх щомісяця розглядає інженерний відділ."))


class LostListItemTests(Case):
    """Laboratory, December 2026: TranslateGemma dropped the blank lines and
    the item "Non-Destructive Examination (NDE)"; the result was "check"."""

    @staticmethod
    def texts(sep="\n\n", bullet="", drop=(), join=None):
        source = [a if i in (0, len(NDE_LIST) - 1) else bullet + a for i, (a, _) in enumerate(NDE_LIST)]
        lines = [b for i, (_, b) in enumerate(NDE_LIST) if i not in drop]
        if join is not None:
            lines[join:join + 2] = [f"{lines[join]}, {lines[join + 1][0].lower()}{lines[join + 1][1:]}"]
        return "\n\n".join([source[0], sep.join(source[1:-1]), source[-1]]), "\n".join(lines)

    def test_lost_item_is_confirmed_and_named(self):
        for terms in (REFERENCE_TERMS, []):
            for sep, bullet in (("\n\n", ""), ("\n", "- ")):
                with self.subTest(glossary=bool(terms), bullet=bullet):
                    r = review(*self.texts(sep, bullet, drop=(2,)), terms=terms)
                    self.assertEqual((r.status, r.completeness, r.lost_lines), (pc.PARTIAL, pc.LOST, 1))
                    self.assertIn("Non-Destructive Examination (NDE)", r.warnings[0])
                    self.assertIn("Переклад неповний", r.warnings[0])

    def test_nothing_is_filled_in(self):
        source, text = self.texts(drop=(2,))
        layout = pl.restore(source, [{"source": source, "text": text, "status": "ok"}], "en", "uk",
                            REFERENCE_TERMS)
        self.assertEqual(layout.text.split(), text.split())
        self.assertEqual((layout.paragraphs, layout.result_paragraphs), (8, 7))

    def test_two_items(self):
        r = review(*self.texts(drop=(2, 5)))
        self.assertEqual((r.completeness, r.lost_lines), (pc.LOST, 2))

    def test_any_item_is_never_called_complete(self):
        for i in range(1, len(NDE_LIST)):
            r = review(*self.texts(drop=(i,)))
            self.assertNotEqual(r.completeness, pc.COMPLETE, NDE_LIST[i][0])
            self.assertNotEqual(r.status, pc.COMPLETE)

    def test_joined_items_are_not_a_confirmed_loss(self):
        for i in range(1, len(NDE_LIST) - 2):
            r = review(*self.texts(join=i))
            self.assertEqual((r.status, r.lost_lines), (pc.CHECK, 0), i)

    def test_all_there(self):
        for sep, bullet in (("\n\n", ""), ("\n", "- ")):
            self.assertEqual(review(*self.texts(sep, bullet)).status, pc.COMPLETE)

    def test_uncertainty_is_said(self):
        # the heading is too short to be missed in the length of the long line
        source = "Scope\n\nThe pump and the valve shall be inspected by the operator before every start-up."
        r = review(source, "Перед кожним пуском оператор має оглянути насос і клапан, а також їхні кріплення.")
        self.assertEqual((r.status, r.completeness), (pc.CHECK, pc.UNCONFIRMED))
        self.assertIn("Повноту не підтверджено", r.warnings[0])
        self.assertIn("в оригіналі 2, у перекладі 1", r.warnings[0])

    def test_sentence_dropped_from_a_paragraph(self):
        r = review("The pump is stopped by the operator before maintenance. The valve is closed and locked. "
                   "The tank is drained completely. The result is recorded.",
                   "Перед обслуговуванням оператор зупиняє насос. Клапан закривають. Результат записують.")
        self.assertEqual(r.completeness, pc.UNCONFIRMED)


class LaboratoryListTests(Case):
    """Numbers and terms of the acceptance list of December 2026."""

    def test_numbers(self):
        self.silent([
            ("The pump ran 1,248 hours.", "Насос працював 1 248 годин."),
            ("A 48-hour test.", "48-годинне випробування."),
            ("The logic is 2-out-of-4.", "Логіка 2 з 4."),
            ("The pressure is 15.7 MPa.", "Тиск становить 15,7 МПа."),
        ])
        self.reports("numbers", [
            ("The pump ran 1,248 hours.", "Насос працював 1.248 годин.", "неоднозначно"),
            ("Report every 30 days.", "Звітувати щомісяця.", "точне число втрачено"),
        ])
        self.reports("designations", [
            ("Use version 3.12 of the software.", "Використовуйте версію 3,12 програми.", "3.12")])

    def test_data_units(self):
        self.silent([("The server has 32 GB and 2 TB.", "Сервер має 32 ГБ і 2 ТБ."),
                     ("Use 10 Gbit/s links.", "Використовуйте канали 10 Гбіт/с."),
                     ("The load is 500 kVA.", "Навантаження становить 500 кВА.")])
        self.reports("units", [("The server has 32 GB.", "Сервер має 32 МБ.", "32 GB → MB")])
        self.reports("numbers", [("The server has 32 GB.", "Сервер має 64 ГБ.", "32 → 64")])

    def test_equivalents(self):
        self.silent([
            ("The NDE is done.", "НК виконано."),
            ("The NDE is done.", "Неруйнівний контроль виконано."),
            ("The I&C system failed.", "АСУ ТП відмовила."),
            ("The I&C cabinets are open.", "Шафи КВПіА відчинено."),
            ("The ECCS is on.", "Система аварійного охолодження активної зони працює."),
            ("The MSIV is shut.", "Відсічну арматуру закрито."),
        ])

    def test_mixed_up_terms(self):
        self.reports("terms", [
            ("The feedwater is hot.", "Питна вода гаряча.", "живильна вода"),
            ("The isolation valve is shut.", "Запобіжний клапан закрито.", "відсічна арматура"),
            ("The suspension of the permit is valid.", "Скасування дозволу чинне.", "призупинення"),
            ("The permit was revoked.", "Дію дозволу призупинено.", "скасування"),
        ])
        self.silent([("The feedwater is not potable water.", "Живильна вода не є питною водою."),
                     ("Isolation valves and safety valves.", "Відсічна та запобіжна арматура.")])


class SpeedTests(unittest.TestCase):
    def test_long_texts(self):
        import time
        started = time.monotonic()
        review("\n".join([SOURCE] * 13)[:30000], "\n".join([FLAT] * 13)[:30000])
        review("Pump 1\n" * 4000, "Насос 1\n" * 3990)
        review("A" * 30000, "А" * 30000)
        review("1 " * 15000, "1 " * 14999)
        self.assertLess(time.monotonic() - started, 20)


if __name__ == "__main__":
    unittest.main()
