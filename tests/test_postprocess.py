import json
import threading
import unittest
from unittest.mock import Mock, patch

import postprocess as pp
import translate_server as server


class DecimalTests(unittest.TestCase):
    def check(self, src, out, expected, lang="Ukrainian"):
        self.assertEqual(pp.postprocess(src, out, lang), expected)

    def test_decimal_point_becomes_comma_for_ukrainian(self):
        self.check("17.6 MPa and 0.003", "17.6 МПа і 0.003", "17,6 МПа і 0,003")

    def test_already_comma_untouched(self):
        self.check("17.6 MPa", "17,6 МПа", "17,6 МПа")

    def test_comma_becomes_point_for_english(self):
        self.check("Тиск 15,7 МПа", "Pressure 15,7 MPa", "Pressure 15.7 MPa", "English")

    def test_references_dates_codes_untouched(self):
        src = "See Table 4.2, clause 5.1, dated 14.03.2025, DBN V.2.6-98:2009, rev. 3.1, IP 10.1.2.3"
        out = "Див. таблицю 4.2, пункт 5.1, від 14.03.2025, ДБН В.2.6-98:2009, ред. 3.1, IP 10.1.2.3"
        self.check(src, out, out)

    def test_number_not_decimal_in_source_untouched(self):
        self.check("Section 4.2 sets 2.5 MPa", "Розділ 4.2 задає 2.5 МПа", "Розділ 4.2 задає 2,5 МПа")

    def test_elevation_and_signs(self):
        self.check("elevation +12.600, ±0.5 mm", "відмітка +12.600, ±0.5 мм", "відмітка +12,600, ±0,5 мм")

    def test_digit_groups_restored(self):
        self.check("1 250 m³ and 10 000 t", "1250 м³ і 10000 т", "1 250 м³ і 10 000 т")

    def test_other_languages_and_empty(self):
        self.check("17.6", "17.6", "17.6", "Esperanto")
        self.assertEqual(pp.postprocess("x", "", "Ukrainian"), "")
        self.assertIsNone(pp.postprocess("x", None, "Ukrainian"))


class EmphasisTests(unittest.TestCase):
    def test_bold_restored_from_italic(self):
        self.assertEqual(pp.fix_emphasis("The **primary circuit** must", "*Перший контур* має"),
                         "**Перший контур** має")

    def test_added_emphasis_removed(self):
        self.assertEqual(pp.fix_emphasis("Inspect the containment", "Огляд *захисної оболонки*"),
                         "Огляд захисної оболонки")

    def test_list_markers_and_math_kept(self):
        self.assertEqual(pp.fix_emphasis("* a\n* b", "* а\n* б"), "* а\n* б")
        self.assertEqual(pp.fix_emphasis("2*3*4", "2*3*4"), "2*3*4")

    def test_mixed_left_alone(self):
        self.assertEqual(pp.fix_emphasis("a *b* **c**", "x *y* **z**"), "x *y* **z**")


def reply(content):
    resp = Mock(status_code=200)
    resp.json.return_value = {"message": {"content": content}}
    return resp


class PipelineTests(unittest.TestCase):
    def test_unit_and_json_paths_postprocess(self):
        with patch.object(server.req_lib, "post", return_value=reply("Тиск 17.6 МПа")):
            self.assertEqual(server._translate_unit("Pressure 17.6 MPa", "English", "Ukrainian",
                                                    threading.Event()), "Тиск 17,6 МПа")
        with patch.object(server.req_lib, "post",
                          return_value=reply(json.dumps({"1": "1250 м³, 148.5 т"}))):
            out = server._translate_json_segments({"1": "1 250 m³, 148.5 t"}, "Ukrainian",
                                                  threading.Event())
        self.assertEqual(out, {"1": "1 250 м³, 148,5 т"})


if __name__ == "__main__":
    unittest.main()
