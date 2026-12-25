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
        answer = self.upload("g.csv", "en,uk\nvalve,клапан\n".encode("cp1251"))    # as Excel saves it
        self.assertEqual(answer.status_code, 400)
        self.assertIn("UTF-8", answer.json()["error"])


if __name__ == "__main__":
    unittest.main()
