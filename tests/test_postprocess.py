import json
import threading
import unittest
from unittest.mock import Mock, patch

import postprocess as pp
import translate_server as server


class NumberFormTests(unittest.TestCase):
    """Numbers must stay exactly as written in the source (owner's decision)."""

    def check(self, src, out, expected):
        self.assertEqual(pp.postprocess(src, out, "Ukrainian"), expected)

    def test_decimal_mark_kept_as_in_source(self):
        self.check("17.6 MPa and 0.003", "17,6 МПа і 0,003", "17.6 МПа і 0.003")
        self.check("Тиск 15,7 МПа", "Pressure 15.7 MPa", "Pressure 15,7 MPa")

    def test_unchanged_numbers_untouched(self):
        self.check("17.6 MPa", "17.6 МПа", "17.6 МПа")

    def test_digit_groups_restored(self):
        self.check("1 234 m³ and 10 000 t", "1234 м³ і 10000 т", "1 234 м³ і 10 000 т")

    def test_dates_codes_ips_untouched(self):
        out = "від 14.03.2025, ДБН В.2.6-98:2009, IP 10.1.2.3, DN 300, C30/37, таблиця 4.2"
        self.check("dated 14.03.2025, DBN V.2.6-98:2009, IP 10.1.2.3, DN 300, C30/37, Table 4.2",
                   out, out)

    def test_ambiguous_source_left_alone(self):
        self.check("both 2.5 and 2,5", "обидва 2,5 і 2.5", "обидва 2,5 і 2.5")

    def test_empty(self):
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
        with patch.object(server.req_lib, "post", return_value=reply("Тиск 17,6 МПа")):
            self.assertEqual(server._translate_unit("Pressure 17.6 MPa", "English", "Ukrainian",
                                                    threading.Event()), "Тиск 17.6 МПа")
        with patch.object(server.req_lib, "post",
                          return_value=reply(json.dumps({"1": "1250 м³, 148,5 т"}, ensure_ascii=False))):
            out = server._translate_json_segments({"1": "1 250 m³, 148.5 t"}, "Ukrainian",
                                                  threading.Event())
        self.assertEqual(out, {"1": "1 250 м³, 148.5 т"})


if __name__ == "__main__":
    unittest.main()
