"""DOCX: numbers as in the source, structure and formatting untouched.

The engine is simulated: ``answers`` maps the texts it gets to translations.
Synthetic documents only.
"""

import io
import re
import unittest
import zipfile
from xml.sax.saxutils import escape

from docx import Document
from lxml import etree

from adapters import docx_merge, ooxml_merge
from tests.integration.office_checks import check_docx, docx_paragraphs, parts
from tests.integration.synthetic_docs import short_docx

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def run(text, props=""):
    return (f"<w:r><w:rPr>{props}</w:rPr>" if props else "<w:r>") + \
        f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


BOLD, SUP = "<w:b/>", '<w:vertAlign w:val="superscript"/>'


def document(*paragraphs) -> bytes:
    """A real package with these paragraphs (inner XML) as its body."""
    base, out = io.BytesIO(), io.BytesIO()
    Document().save(base)
    body = "".join(f"<w:p>{p}</w:p>" for p in paragraphs)
    with zipfile.ZipFile(base) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = src.read(item)
            if item.filename == "word/document.xml":
                data = re.sub(rb"(<w:body>).*(</w:body>)",
                              lambda m: m[1] + body.encode() + m[2], data, flags=re.DOTALL)
            dst.writestr(item, data)
    return out.getvalue()


def sent(copy: bytes) -> list[str]:
    return docx_paragraphs(copy)


def engine(copy: bytes, answer) -> bytes:
    """The engine's file: every paragraph of the copy translated."""
    data = parts(copy)
    root = etree.fromstring(data["word/document.xml"])
    for t in root.iter(f"{{{W}}}t"):
        t.text = answer(t.text)
    data["word/document.xml"] = etree.tostring(root)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, body in data.items():
            zf.writestr(name, body)
    return out.getvalue()


def translate(src: bytes, answers, lang_from="English", lang_to="Ukrainian"):
    answer = answers if callable(answers) else lambda t: answers.get(t, "«" + t + "»")
    return ooxml_merge.merge(src, engine(ooxml_merge.prepare(src, "docx"), answer), "docx",
                             lang_from, lang_to)


def runs(data: bytes) -> list[tuple]:
    """(text, bold, superscript) of the runs with text."""
    return [(r.text, bool(r.bold), bool(r.font.superscript))
            for p in Document(io.BytesIO(data)).paragraphs for r in p.runs if r.text]


class NumberTests(unittest.TestCase):
    def one(self, source, answer, **kw):
        out = translate(document(run(source)), {source: answer}, **kw)
        return docx_paragraphs(out.data)[0], out.warnings

    def test_numbers_get_the_spelling_of_the_source(self):
        """Laboratory acceptance of PR #18: 1234, 0,35 and 12,5 МПа."""
        for source, answer, expected in (
                ("The flow rate is 1 234 m3/h.", "Витрата становить 1234 м3/год.",
                 "Витрата становить 1 234 м3/год."),
                ("Leak rate 0.35 l/h at 12.5 MPa.", "Витік 0,35 л/год за 12,5 МПа.",
                 "Витік 0.35 л/год за 12.5 МПа."),
                ("Cool down to -40.5 °C.", "Охолодити до -40,5 °C.", "Охолодити до -40.5 °C."),
                ("Range 5.5-10.5 mm", "Діапазон 5,5-10,5 мм", "Діапазон 5.5-10.5 мм"),
                ("Volume 12,345.6 m3", "Об'єм 12 345,6 м3", "Об'єм 12,345.6 м3")):
            with self.subTest(source):
                self.assertEqual(self.one(source, answer), (expected, ()))

    def test_changed_values_never_replace_the_source(self):
        for answer, words in (("Тиск 12,6 МПа.", "12.5 → 12,6"), ("Тиск високий.", "12.5"),
                              ("Тиск 12,5 кПа.", "kPa"), ("Тиск 125 бар.", "125")):
            with self.subTest(answer):
                text, warnings = self.one("Pressure 12.5 MPa.", answer)
                self.assertEqual(text, "Pressure 12.5 MPa.")
                self.assertIn(words, " ".join(warnings))
                self.assertIn("ОРИГІНАЛУ", warnings[0])

    def test_doubtful_values_are_kept_visible_and_reported(self):
        for answer, words in (("Тиск 12,5 МПа за 20 °C.", "20"), ("Тиск 12,5.", "без одиниці")):
            with self.subTest(answer):
                text, warnings = self.one("Pressure 12.5 MPa.", answer)
                self.assertEqual(text, answer.replace("12,5", "12.5"))
                self.assertIn(words, " ".join(warnings))

    def test_unit_alone_in_a_table_cell(self):
        self.assertEqual(self.one("mm", "мм"), ("мм", ()))
        self.assertIn("mm → м", self.one("mm", "м")[1][0])

    def test_codes_and_dates_are_not_rewritten(self):
        source = "See V.2.6-98, 14.03.2025 and 2.6 m."
        self.assertEqual(self.one(source, "Див. V.2.6-98, 14.03.2025 та 2,6 м.")[0],
                         "Див. V.2.6-98, 14.03.2025 та 2.6 м.")


class SplitNumberTests(unittest.TestCase):
    """Word cuts numbers in several runs."""

    def test_same_look(self):
        noise = '<w:lang w:val="en-US"/>'
        for pieces in (("Flow 1", " 2", "34 m3/h"), ("Flow 1 234 m", "3", "/h"),
                       ("Fl", "ow 1 23", "4", " m3/h")):
            with self.subTest(pieces):
                src = document('<w:proofErr w:type="spellStart"/>'.join(
                    run(p, noise if i % 2 else "") for i, p in enumerate(pieces)))
                self.assertEqual(sent(ooxml_merge.prepare(src, "docx")), ["Flow 1 234 m3/h"])
                out = translate(src, {"Flow 1 234 m3/h": "Витрата 1234 м3/год"})
                self.assertEqual(docx_paragraphs(out.data), ["Витрата 1 234 м3/год"])
                self.assertEqual(out.warnings, ())
                check_docx(src, out.data)

    def test_part_of_the_number_is_bold(self):
        src = document(run("Pressure 12") + run(".5", BOLD) + run(" MPa at most"))
        good = {"Pressure 12.5 MPa at most": "Тиск 12,5 МПа щонайбільше",
                "Pressure": "Тиск", "MPa at most": "МПа щонайбільше"}
        out = translate(src, good)
        self.assertEqual(runs(out.data), [("Тиск 12", False, False), (".5", True, False),
                                          (" МПа щонайбільше", False, False)])
        # the sentence is no use: the segments are, and the number is not in them
        for spoiled in ("Тиск 13 МПа щонайбільше", ""):
            out = translate(src, {**good, "Pressure 12.5 MPa at most": spoiled})
            self.assertEqual(docx_paragraphs(out.data), ["Тиск 12.5 МПа щонайбільше"])
            self.assertEqual(out.warnings, ())
            check_docx(src, out.data)

    def test_number_goes_over_a_link_and_a_tracked_insertion(self):
        src = document(run("Limit 1 ") + f'<w:ins w:id="1" w:author="a">{run("2")}</w:ins>'
                       + run("34 mm for ") + f'<w:hyperlink w:anchor="x">{run("pipes")}'
                       "</w:hyperlink>")
        out = translate(src, {"Limit": "Межа", "mm for": "мм для", "pipes": "труб"})
        self.assertEqual(docx_paragraphs(out.data), ["Межа 1 234 мм для труб"])
        check_docx(src, out.data)

    def test_raised_digit_of_a_unit(self):
        src = document(run("Flow 1 234 m") + run("3", SUP) + run("/h"))
        out = translate(src, {"Flow 1 234 m3/h": "Витрата 1234 м3/год",
                              "Flow 1 234 m": "Витрата 1234 м", "/h": "/год"})
        self.assertEqual(runs(out.data), [("Витрата 1 234 м", False, False), ("3", False, True),
                                          ("/год", False, False)])
        self.assertEqual(out.warnings, ())

    def test_tab_and_break_do_not_join_numbers(self):
        src = document("<w:r><w:t>Items 1</w:t><w:tab/><w:t>234 mm</w:t><w:br/>"
                       "<w:t>567 items</w:t></w:r>")
        self.assertEqual(sent(ooxml_merge.prepare(src, "docx")),
                         ["Items 1", "234 mm", "567 items"])
        check_docx(src, translate(src, lambda t: "УК " + t).data)


class FormattingTests(unittest.TestCase):
    SENTENCE = (run("The ") + run("feed pump", BOLD) + run(" runs at ") + run("12.5 MPa", BOLD)
                + run("."))
    WHOLE = "The feed pump runs at 12.5 MPa."
    PIECES = {"The": "Цей", "feed pump": "живильний насос", "runs at": "працює за",
              "12.5 MPa": "12,5 МПа"}

    def test_sentence_is_translated_whole_and_stays_bold_where_it_was(self):
        src = document(self.SENTENCE)
        out = translate(src, {**self.PIECES, self.WHOLE: "Живильний насос працює за 12,5 МПа."})
        self.assertEqual(runs(out.data), [
            ("Живильний насос", True, False), (" працює за ", False, False),
            ("12.5 МПа", True, False), (".", False, False)])
        check_docx(src, out.data)

    def test_segments_are_used_if_a_part_cannot_be_found(self):
        src = document(self.SENTENCE)
        for whole in ("За 12,5 МПа працює живильний насос.",             # other order
                      "Живильна помпа працює за 12,5 МПа.",              # other word
                      "Живильний насос, живильний насос: 12,5 МПа.",     # twice
                      "Живильний насос працює за 13 МПа.", ""):
            with self.subTest(whole):
                out = translate(src, {**self.PIECES, self.WHOLE: whole})
                self.assertEqual(docx_paragraphs(out.data),
                                 ["Цей живильний насос працює за 12.5 МПа."])
                self.assertEqual([r[1] for r in runs(out.data)], [False, True] * 2 + [False])
                check_docx(src, out.data)

    def test_everything_but_the_words_is_the_original(self):
        """Fields, notes, tracked changes, text boxes, tables, controls."""
        field = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> PAGE '
                 '</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                 + run("3") + '<w:r><w:fldChar w:fldCharType="end"/></w:r>')
        box = ('<w:r><w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml"><v:textbox>'
               f'<w:txbxContent><w:p>{run("Box of 0.35 l")}</w:p></w:txbxContent>'
               "</v:textbox></v:shape></w:pict></w:r>")
        src = document(
            "<w:pPr><w:keepNext/></w:pPr>" + run("Page ") + field + run(" of the manual"),
            run("Old ") + f'<w:del w:id="2" w:author="a"><w:r><w:delText>5 mm</w:delText></w:r>'
            "</w:del>" + run("text") + '<w:r><w:footnoteReference w:id="1"/></w:r>' + run(" end"),
            box + run("After the box"),
            '<w:sdt><w:sdtContent>' + run("Control 1 234") + "</w:sdtContent></w:sdt>",
            "<w:r><w:t>High</w:t><w:noBreakHyphen/><w:t>pressure pi</w:t><w:softHyphen/>"
            "<w:t>pe</w:t></w:r>",
            run("DN 300"), run("1RL21AA001"), run("15.7"), "")
        copy = sent(ooxml_merge.prepare(src, "docx"))
        self.assertNotIn("1RL21AA001", copy)
        self.assertNotIn("15.7", copy)
        self.assertIn("High-pressure pipe", copy)
        out = translate(src, lambda t: "УК " + t.replace("1 234", "1234").replace("0.35", "0,35"))
        check_docx(src, out.data)
        text = "\n".join(docx_paragraphs(out.data))
        for expected in ("УК Page 3 УК of the manual", "УК Box of 0.35 l", "УК Control 1 234",
                         "УК High-pressure pipe", "\n15.7\n"):
            self.assertIn(expected, text)
        self.assertEqual(out.warnings, ())

    def languages(self, src, **kw):
        """[(text, attributes of w:lang)] of the runs with text, by short names."""
        out = translate(src, lambda t: "Тиск 6.00 МПа" if "5.75" in t else "«" + t + "»", **kw).data
        self.assertEqual(parts(out).keys(), parts(src).keys())
        root = etree.fromstring(parts(out)["word/document.xml"])
        found = []
        for r in root.iter(f"{{{W}}}r"):
            text = "".join(t.text or "" for t in r.iter(f"{{{W}}}t"))
            if text:
                lang = r.find(f"{{{W}}}rPr/{{{W}}}lang")
                found.append((text, {} if lang is None else
                              {k.rpartition("}")[2]: v for k, v in lang.attrib.items()}))
        return found, root, out

    def test_proofing_language_is_that_of_the_translation(self):
        english = '<w:lang w:val="en-US" w:eastAsia="zh-CN"/>'
        src = document(
            '<w:proofErr w:type="spellStart"/>' + run("Pump", english)
            + '<w:proofErr w:type="spellEnd"/>',
            run("Valve", '<w:b/><w:rPrChange w:id="1" w:author="a"><w:rPr/></w:rPrChange>'),
            run("Gate"), run("1RL05AA001", english), run("Pressure 5.75 MPa", english))
        found, root, out = self.languages(src)
        self.assertEqual(found, [
            ("«Pump»", {"val": "uk-UA", "eastAsia": "zh-CN"}), ("«Valve»", {"val": "uk-UA"}),
            ("«Gate»", {"val": "uk-UA"}),
            # kept as in the source, together with its language
            ("1RL05AA001", {"val": "en-US", "eastAsia": "zh-CN"}),
            ("Pressure 5.75 MPa", {"val": "en-US", "eastAsia": "zh-CN"})])
        # a record of a tracked change stays the last property, properties come first
        self.assertEqual([[etree.QName(x).localname for x in p] for p in root.iter(f"{{{W}}}rPr")][1],
                         ["b", "lang", "rPrChange"])
        self.assertTrue(all(r[0].tag == f"{{{W}}}rPr" for r in root.iter(f"{{{W}}}r")))
        # results of the last check were about the source text
        self.assertEqual(list(root.iter(f"{{{W}}}proofErr")), [])
        self.assertIn(b"proofState", parts(src)["word/settings.xml"])
        self.assertNotIn(b"proofState", parts(out)["word/settings.xml"])

    def test_proofing_language_of_other_scripts(self):
        for name, want in (("Japanese", {"eastAsia": "ja-JP"}), ("Arabic", {"bidi": "ar-SA"}),
                           ("German", {"val": "de-DE"}), ("Klingon", {})):
            with self.subTest(name):
                found, _, _ = self.languages(document(run("Pump")), lang_to=name)
                self.assertEqual(found, [("«Pump»", want)])

    def test_headers_footers_and_table_cells(self):
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "Pressure 12.5 MPa"
        doc.sections[0].footer.paragraphs[0].text = "Edition 0.35"
        table = doc.add_table(2, 2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "Merged 1 234 mm"
        table.cell(1, 1).text = "0.35"
        buf = io.BytesIO()
        doc.save(buf)
        copy = sent(ooxml_merge.prepare(buf.getvalue(), "docx"))
        self.assertEqual(copy, ["Merged 1 234 mm", "Edition 0.35", "Pressure 12.5 MPa"])
        out = translate(buf.getvalue(), lambda t: "УК " + t.replace(".", ",")
                        .replace("1 234", "1234"))
        check_docx(buf.getvalue(), out.data)
        got = Document(io.BytesIO(out.data))
        self.assertEqual(got.sections[0].header.paragraphs[0].text, "УК Pressure 12.5 MPa")
        self.assertEqual(got.tables[0].cell(0, 0).text, "УК Merged 1 234 mm")


class MatchingTests(unittest.TestCase):
    def test_order_of_the_result_does_not_matter_but_every_id_does(self):
        src = document(run("One text"), run("Two texts"))
        result = engine(ooxml_merge.prepare(src, "docx"), {"One text": "Один",
                                                           "Two texts": "Два"}.get)

        def body(change):
            data = parts(result)
            root = etree.fromstring(data["word/document.xml"])
            change(root[0])
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w") as zf:
                zf.writestr("word/document.xml", etree.tostring(root))
            return out.getvalue()
        swapped = ooxml_merge.merge(src, body(lambda b: b.append(b[0])), "docx")
        self.assertEqual(docx_paragraphs(swapped.data), ["Один", "Два"])
        for change in (lambda b: b.remove(b[0]),
                       lambda b: b[0].set("iaid", b[1].get("iaid")),
                       lambda b: b[0].attrib.clear(),
                       lambda b: b[0].set("iaid", b[0].get("iaid")[:-1] + "7"),
                       lambda b: b.append(etree.fromstring(f'<w:p xmlns:w="{W}"/>'))):
            with self.assertRaises(ooxml_merge.Mismatch):
                ooxml_merge.merge(src, body(change), "docx")

    def test_result_of_another_document_is_refused(self):
        a, b = document(run("One text")), document(run("Two texts"))
        with self.assertRaises(ooxml_merge.Mismatch):
            ooxml_merge.merge(a, ooxml_merge.prepare(b, "docx"), "docx")

    def test_lost_translation_keeps_the_source_and_is_reported(self):
        src = document(run("One text"), run("Two texts"))
        out = translate(src, {"One text": " ", "Two texts": "Два"})
        self.assertEqual(docx_paragraphs(out.data), ["One text", "Два"])
        self.assertIn("Не перекладено", out.warnings[0])

    def test_document_without_words(self):
        src = document(run("15.7"), "")
        self.assertEqual(sent(ooxml_merge.prepare(src, "docx")), [])
        check_docx(src, translate(src, {}).data)

    def test_very_long_paragraph_is_translated_but_said_to_be_unchecked(self):
        text = "Weld W-1 of 0.35 mm. " * 2000
        out = translate(document(run(text)), lambda t: "УК " + t.replace("0.35", "0,35"))
        self.assertEqual(docx_paragraphs(out.data), ["УК " + text])
        self.assertIn("Числа не перевірено", out.warnings[0])

    def test_copy_has_only_the_texts(self):
        copy = parts(ooxml_merge.prepare(short_docx(), "docx"))
        self.assertEqual(set(copy), set(docx_merge._PLAIN) | {"word/document.xml"})


if __name__ == "__main__":
    unittest.main()
