import base64
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import glossary as g
import translate_server as server

BUILTIN = g.Glossary(g.load_dir(server.GLOSSARY_DIR))


def reply(content):
    resp = Mock(status_code=200)
    resp.json.return_value = {"message": {"content": content}}
    return resp


class ParseTests(unittest.TestCase):
    def test_csv_with_header_semicolon_and_bom(self):
        data = "\ufeffuk;en;note\nтеплоносій;coolant;x\n".encode("utf-8")
        self.assertEqual(g.parse_csv(data), [g.Entry("coolant", "теплоносій", "", "x")])

    def test_csv_without_header(self):
        self.assertEqual(g.parse_csv("weld,зварне з'єднання\n,skip\n".encode()),
                         [g.Entry("weld", "зварне з'єднання")])

    def test_tbx(self):
        tbx = b"""<?xml version="1.0"?><martif type="TBX"><text><body>
          <termEntry><descrip type="subjectField">nuclear</descrip>
            <langSet xml:lang="en"><tig><term>steam generator</term></tig></langSet>
            <langSet xml:lang="uk"><tig><term>\xd0\xbf\xd0\xb0\xd1\x80\xd0\xbe\xd0\xb3\xd0\xb5\xd0\xbd\xd0\xb5\xd1\x80\xd0\xb0\xd1\x82\xd0\xbe\xd1\x80</term></tig></langSet>
          </termEntry></body></text></martif>"""
        self.assertEqual(g.parse_tbx(tbx), [g.Entry("steam generator", "парогенератор", "nuclear", "")])

    def test_tbx_with_entities_rejected(self):
        with self.assertRaises(g.GlossaryError):
            g.parse_tbx(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><martif/>')

    def test_builtin_glossaries_parse(self):
        self.assertGreater(len(BUILTIN), 100)


class MatchTests(unittest.TestCase):
    def test_plural_hyphen_and_case(self):
        found = BUILTIN.find("All Welds and Load-Bearing Walls; four steam generators.",
                             "English", "Ukrainian")
        sources = {s for s, _, _ in found}
        self.assertTrue({"weld", "load-bearing wall", "steam generator"} <= sources)

    def test_longest_term_wins(self):
        found = BUILTIN.find("the spent fuel pool", "English", "Ukrainian")
        self.assertEqual([s for s, _, _ in found], ["spent fuel pool"])

    def test_no_partial_word_matches(self):
        self.assertNotIn("weld", {s for s, _, _ in BUILTIN.find("welding", "English", "Ukrainian")})

    def test_ukrainian_inflection(self):
        found = BUILTIN.find("Тиск у першому контурі та неруйнівного контролю", "Ukrainian", "English")
        self.assertIn(("перший контур", "primary circuit"), {(s, t) for s, t, _ in found})
        self.assertIn("non-destructive testing", {t for _, t, _ in found})

    def test_other_pairs_get_no_hint(self):
        self.assertEqual(BUILTIN.find("coolant", "English", "German"), [])

    def test_prompt_hint(self):
        hint = g.prompt_hint([("coolant", "теплоносій", "")], "Ukrainian")
        self.assertIn("- coolant = теплоносій", hint)
        self.assertEqual(g.prompt_hint([], "Ukrainian"), "")


class AtomicTermTests(unittest.TestCase):
    """Terms and abbreviations of the nuclear glossary, with their context."""

    def find(self, text, src="English"):
        return {s: t for s, t, _ in BUILTIN.find(text, src, "Ukrainian")}

    def test_abbreviations_keep_their_source_form(self):
        found = self.find("After a LOCA the ECCS feeds the RCS and the MSIVs close.")
        self.assertEqual(found, {"LOCA": "аварія з втратою теплоносія (LOCA)", "ECCS": "САОЗ (ECCS)",
                                 "RCS": "перший контур (RCS)", "MSIV": "відсічна арматура (MSIV)"})
        self.assertEqual(sorted(BUILTIN.abbreviations("LOCA and RCS", "auto", "Ukrainian")),
                         ["LOCA", "RCS"])
        self.assertEqual(BUILTIN.abbreviations("LOCA", "English", "German"), [])

    def test_abbreviation_after_its_full_name(self):
        found = self.find("The reactor coolant system (RCS) is cooled.")
        self.assertEqual(found, {"reactor coolant system": "система теплоносія реактора", "RCS": "RCS"})

    def test_terms(self):
        found = self.find("The interlock keeps the safety margin of the spent fuel pool; "
                          "fuel reload; coolant")
        self.assertEqual(found, {
            "interlock": "блокування", "safety margin": "запас безпеки",
            "spent fuel pool": "басейн витримки відпрацьованого ядерного палива",
            "fuel reload": "перевантаження палива", "coolant": "теплоносій"})

    def test_context_decides(self):
        self.assertEqual(self.find("Automatic scram of the reactor"), {"scram": "аварійний захист (АЗ)"})
        self.assertEqual(self.find("SCRAM-SHA-256 authentication, scram"), {})
        self.assertEqual(self.find("radar cross section RCS"), {})
        self.assertEqual(self.find("car engine coolant"), {"coolant": "охолоджувальна рідина"})
        # the context is the line of the term, not the whole request
        self.assertEqual(self.find("antifreeze\nreactor coolant"), {"coolant": "теплоносій"})

    def test_abbreviations_match_only_in_capitals(self):
        self.assertEqual(self.find("a loca lization and rcs"), {})

    def test_ukrainian_to_english(self):
        found = {s: t for s, t, _ in BUILTIN.find("САОЗ, перший контур, аварійний захист",
                                                  "Ukrainian", "English")}
        self.assertEqual(found["САОЗ"], "ECCS")
        self.assertEqual(found["перший контур"], "primary circuit")
        self.assertIn("scram", found.values())

    def test_own_entry_replaces_every_built_in_one(self):
        own = g.Glossary([g.Entry("coolant", "холодоагент")] + g.load_dir(server.GLOSSARY_DIR))
        for text in ("coolant", "car engine coolant"):
            self.assertEqual([t for _, t, _ in own.find(text, "English", "Ukrainian")], ["холодоагент"])

    def test_context_survives_export(self):
        e = g.Entry("coolant", "x", "", "n", "a|!b")
        self.assertEqual(g.parse_csv(g.to_csv([e])), [e])
        self.assertEqual(g.parse_csv("en,uk,domain,note\na,b,c,d\n".encode()), [g.Entry("a", "b", "c", "d")])


class PromptInjectionTests(unittest.TestCase):
    def test_unit_prompt_contains_found_terms_only(self):
        with patch.object(server.req_lib, "post", return_value=reply("x")) as post:
            server._translate_unit("The coolant pump.", "English", "Ukrainian", threading.Event())
        prompt = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn("coolant = теплоносій", prompt)
        self.assertNotIn("formwork", prompt)
        self.assertTrue(prompt.rstrip().endswith("The coolant pump."))

    def test_json_batch_prompt_contains_terms(self):
        with patch.object(server.req_lib, "post",
                          return_value=reply(json.dumps({"1": "a"}))) as post:
            server._translate_json_segments({"1": "Check the containment."}, "Ukrainian",
                                            threading.Event())
        prompt = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn("containment = захисна оболонка", prompt)

    def test_disabled_glossary(self):
        with patch.object(server, "GLOSSARY_ENABLED", False), \
                patch.object(server.req_lib, "post", return_value=reply("x")) as post:
            server._translate_unit("The coolant pump.", "English", "Ukrainian", threading.Event())
        self.assertNotIn("теплоносій", post.call_args.kwargs["json"]["messages"][0]["content"])


class AdminGlossaryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "glossary_custom.csv")
        self.p = patch.object(server, "GLOSSARY_CUSTOM", self.path)
        self.p.start()
        self.pw = patch.object(server, "ADMIN_ENV_PASSWORD", "glossary-test-pass")
        self.pw.start()
        server.reload_glossary()
        auth = base64.b64encode(
            f"{server.CFG.get('auth_user', 'admin')}:glossary-test-pass".encode()).decode()
        self.client = TestClient(server.app, headers={"Authorization": f"Basic {auth}"})

    def tearDown(self):
        self.pw.stop()
        self.p.stop()
        server.reload_glossary()
        self.dir.cleanup()

    def upload(self, name, data, mode="merge"):
        return self.client.post("/admin/glossary", files={"file": (name, data)}, data={"mode": mode})

    def test_requires_auth(self):
        self.assertIn(TestClient(server.app).get("/admin/glossary").status_code, (401, 503))

    def test_upload_overrides_builtin_and_merges(self):
        r = self.upload("g.csv", "en,uk\ncoolant,охолоджувач-тест\n".encode())
        self.assertEqual(r.status_code, 200, r.text)
        self.upload("g2.csv", "en,uk\nwidget,віджет\n".encode())
        info = self.client.get("/admin/glossary").json()
        self.assertEqual(info["custom_terms"], 2)
        found = dict((s, t) for s, t, _ in server.GLOSSARY.find("coolant", "English", "Ukrainian"))
        self.assertEqual(found["coolant"], "охолоджувач-тест")
        export = self.client.get("/admin/glossary/export").text
        self.assertIn("widget,віджет", export)

    def test_replace_and_clear(self):
        self.upload("g.csv", "en,uk\na1,б1\n".encode())
        self.upload("g.csv", "en,uk\na2,б2\n".encode(), mode="replace")
        self.assertEqual(self.client.get("/admin/glossary").json()["custom_terms"], 1)
        self.client.post("/admin/glossary/clear")
        self.assertEqual(self.client.get("/admin/glossary").json()["custom_terms"], 0)
        self.assertFalse(os.path.exists(self.path))

    def test_bad_file_rejected(self):
        self.assertEqual(self.upload("g.docx", b"x").status_code, 400)
        self.assertEqual(self.upload("g.csv", b"only one column\n").status_code, 400)


if __name__ == "__main__":
    unittest.main()
