"""Glossary matching and metrics of the /polyglot page (polyglot_glossary)."""

import json
import os
import unittest

import glossary
import polyglot_glossary as pg
import translate_server as server
from polyglot_glossary import NPP, OWN, SHARED, Term

NPP_TERMS = pg.load_npp()
SHARED_TERMS = [Term(e.en, e.uk, origin=SHARED) for e in server.GLOSSARY.entries]
with open(os.path.join(os.path.dirname(__file__), "corpus", "polyglot_npp_cases.json"),
          encoding="utf-8") as fh:
    CASES = json.load(fh)


def found(text, terms, lang="en"):
    return {f.term.source: f.term.target for f in pg.find(text, terms, lang)}


def all_terms(own=()):
    return pg.combine(own, NPP_TERMS, SHARED_TERMS, "en", "uk")


class SourceTests(unittest.TestCase):
    def test_required_terms(self):
        for case in CASES:
            with self.subTest(case["id"]):
                hits = pg.find(case["text"], all_terms(), "en")
                npp = {f.term.source: f.term.target for f in hits if f.term.origin == NPP}
                self.assertEqual(npp, case["terms"])

    def test_case_is_ignored(self):
        terms = [Term("Chief Shift SUPERVISOR", "начальник зміни"), Term("Msiv", "клапан")]
        self.assertEqual(len(found("chief shift supervisor closed the MSIV", terms)), 2)

    def test_whole_words_only(self):
        self.assertEqual(found("Welding, unwelded, interlocking, weldable", [
            Term("weld", "шов"), Term("interlock", "блокування")]), {})

    def test_word_forms_and_line_breaks(self):
        terms = [Term("fuel assembly", "тепловиділяюча збірка"), Term("spent fuel pool", "басейн"),
                 Term("valve", "клапан")]
        text = "Fuel assemblies in the spent-fuel\npool; the valve’s stem"
        self.assertEqual(len(found(text, terms)), 3)

    def test_variants(self):
        term = Term("MSIV", "клапан", ("main steam isolation valve",))
        hit, = pg.find("Main steam isolation valves (MSIVs) and MSIV", [term], "en")
        self.assertEqual(hit.surfaces, ["Main steam isolation valves", "MSIVs", "MSIV"])

    def test_longest_phrase_wins_also_over_own_short_term(self):
        own = [Term("header", "заголовок", origin=OWN)]
        self.assertEqual(found("the feedwater distribution header", all_terms(own)),
                         {"feedwater distribution header": "колектор живильної води"})
        both = found("feedwater distribution header and feedwater", all_terms(own))
        self.assertIn("feedwater", both)

    def test_own_term_replaces_the_same_term(self):
        own = [Term("COOLANT", "охолодник")]
        terms = all_terms(own)
        self.assertEqual(found("coolant", terms), {"COOLANT": "охолодник"})
        self.assertEqual(sum(t.source.lower() == "coolant" for t in terms), 1)

    def test_own_term_wins_over_a_variant_of_another(self):
        own = [Term("main steam isolation valve", "ГПВК")]
        self.assertEqual(found("main steam isolation valve", all_terms(own)),
                         {"main steam isolation valve": "ГПВК"})

    def test_rcs_and_eccs_are_different(self):
        terms = all_terms()
        self.assertEqual(found("The ECCS started.", terms), {"ECCS": "САОЗ"})
        self.assertEqual(found("The RCS is hot.", terms), {"RCS": "перший контур"})
        self.assertEqual(found("The reactor coolant system is hot.", terms),
                         {"RCS": "перший контур"})
        self.assertEqual(found("The emergency core cooling system started.", terms), {
            "emergency core cooling system": "система аварійного охолодження активної зони"})

    def test_primary_circuit_does_not_become_an_abbreviation(self):
        terms = pg.combine([], NPP_TERMS, SHARED_TERMS, "uk", "en")
        self.assertEqual(found("Тиск першого контуру", terms, "uk"),
                         {"перший контур": "primary circuit"})
        self.assertEqual(found("Запустилася САОЗ", terms, "uk"), {"САОЗ": "ECCS"})

    def test_ukrainian_source(self):
        terms = pg.combine([], NPP_TERMS, SHARED_TERMS, "uk", "en")
        hits = found("Після закриття головного парового відсічного клапана зросла "
                     "температура теплоносія та витрата живильної води.", terms, "uk")
        self.assertEqual({hits[k] for k in hits}, {"MSIV", "coolant", "feedwater"})

    def test_ukrainian_word_forms_do_not_catch_other_words(self):
        terms = [Term("реактор", "reactor"), Term("вода", "water")]
        self.assertEqual(found("реакторний, реактив, водень", terms, "uk"), {})
        self.assertEqual(len(found("біля реактора немає води", terms, "uk")), 2)

    def test_other_directions_use_only_own_terms(self):
        self.assertEqual(pg.combine([], NPP_TERMS, SHARED_TERMS, "en", "de"), [])

    def test_test_list_does_not_reach_other_engines(self):
        shared = {e.en for e in glossary.load_dir(server.GLOSSARY_DIR)}
        self.assertNotIn("runback", shared)


class ReportTests(unittest.TestCase):
    def report(self, source, translation, in_prompt=None):
        terms = all_terms()
        hits = pg.find(source, terms, "en")
        ids = set(range(len(hits))) if in_prompt is None else in_prompt
        return pg.report(len(terms), hits, ids, translation, "uk")

    def test_inflected_equivalents_are_detected(self):
        r = self.report("Coolant and feedwater; the MSIV; the spent fuel pool; suspension of permit",
                        "Нагрів теплоносія та живильної води; стан головного парового відсічного "
                        "клапана; у басейні витримки відпрацьованого ядерного палива; "
                        "призупиненням дії дозволу")
        self.assertEqual((r["found"], r["in_prompt"], r["detected"], r["review"]), (5, 5, 5, []))

    def test_absent_equivalent_is_listed_for_review(self):
        r = self.report("The coolant and the interlock", "Охолоджувач і блокуванням", {1})
        self.assertEqual((r["found"], r["in_prompt"], r["detected"]), (2, 1, 1))
        self.assertEqual([x["target"] for x in r["review"]], ["теплоносій"])

    def test_rcs_and_eccs_are_detected_separately(self):
        source = "The RCS pressure dropped and the ECCS started."
        for translation, missing in (
                ("Тиск у першому контурі знизився, запустилася САОЗ.", []),
                ("Тиск у системі теплоносія реактора знизився, запустилася система "
                 "аварійного охолодження активної зони.", []),
                ("Тиск у САОЗ знизився, запустилася САОЗ.", ["RCS"]),
                ("Тиск у першому контурі знизився, запустився перший контур.", ["ECCS"])):
            with self.subTest(translation):
                review = self.report(source, translation)["review"]
                self.assertEqual([x["source"] for x in review], missing)

    def test_part_of_a_longer_equivalent_does_not_count(self):
        r = self.report("Feedwater enters the feedwater distribution header.",
                        "Вода надходить у колектор живильної води.")
        self.assertEqual([x["target"] for x in r["review"]], ["живильна вода"])

    def test_no_matches(self):
        r = self.report("The meeting is on Tuesday.", "Зустріч у вівторок.")
        self.assertEqual((r["found"], r["in_prompt"], r["detected"], r["review"]), (0, 0, 0, []))
        self.assertGreater(r["loaded"], 100)

    def test_abbreviations(self):
        source = "RHR and HPCI; both MSIVs closed; pressure 12.5 MPa"
        hits = pg.find(source, all_terms(), "en")
        self.assertEqual(pg.missing_abbreviations(source, "RHR і САОЗ", hits), ["HPCI"])
        self.assertEqual(pg.missing_abbreviations(source, "RHR і HPCI", hits), [])


if __name__ == "__main__":
    unittest.main()
