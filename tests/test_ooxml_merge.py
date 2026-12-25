"""XLSX/PPTX fidelity with a simulated engine (no DocuTranslate needed).

``engine_xlsx`` and ``engine_pptx`` repeat what DocuTranslate 1.7.11 does to
a file, including the damage; the tests check that nothing of it reaches the
result.  The same checks run against a real DocuTranslate in
``tests/integration/test_office_fidelity.py``.  Synthetic files only.
"""

import io
import unittest
import xml.etree.ElementTree as ET
import zipfile

from pptx import Presentation

from adapters import ooxml_merge
from adapters.ooxml_merge import Mismatch
from tests.integration.office_checks import (
    check_package, check_pptx, check_xlsx, parts, pptx_paragraphs, xlsx_texts, _XLSX_TEXT)
from tests.integration.synthetic_office import edit_package, rich_pptx, rich_xlsx

S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
UK = {"Item": "Позиція", "Quantity": "Кількість", "Parameter": "Параметр",
      "Flow 1 234 m3/h, leak rate 0.35 l/h, pressure 12.5 MPa":
          "Витрата 1234 м3/год, витік 0,35 л/год, тиск 12,5 МПа",
      "0.35": "0,35", "0012": "12", "1 234": "1234"}


def uk(text: str) -> str:
    return UK.get(text, "УК " + text)


def engine_xlsx(data: bytes, translate=uk) -> bytes:
    def edit(name, text):
        if name == "xl/sharedStrings.xml" or name.startswith(("xl/worksheets/sheet", "xl/tables")):
            root = ET.fromstring(text)
            for t in root.iter(S + "t"):
                if t.text and t.text.strip():
                    t.text = translate(t.text)
            for c in root.iter(S + "tableColumn"):
                c.set("name", translate(c.get("name")))
            return ET.tostring(root, encoding="unicode")
        return text
    return edit_package(data, edit)


def engine_pptx(data: bytes, translate=uk) -> bytes:
    """Neighbouring runs with one ``baseline`` are joined, as the engine does."""
    prs = Presentation(io.BytesIO(data))

    def paragraph(p):
        groups = []
        for r in p.runs:
            if not r.text:
                continue
            mark = r._r.rPr.get("baseline") if r._r.rPr is not None else None
            if groups and groups[-1][0] == mark:
                groups[-1][1].append(r)
            else:
                groups.append((mark, [r]))
        for _, runs in groups:
            text = "".join(r.text for r in runs)
            if text.strip():
                runs[0].text = translate(text.strip())     # models drop outer spaces
                runs[0]._r.get_or_add_rPr().set("lang", "en-US")     # what DocuTranslate 1.7.11 writes for Ukrainian
                for r in runs[1:]:
                    r.text = ""

    def shape(sh):
        if hasattr(sh, "shapes"):
            for x in sh.shapes:
                shape(x)
        elif getattr(sh, "has_table", False) and sh.has_table:
            for row in sh.table.rows:
                for c in row.cells:
                    for p in c.text_frame.paragraphs:
                        paragraph(p)
        elif sh.has_text_frame:
            for p in sh.text_frame.paragraphs:
                paragraph(p)

    for slide in prs.slides:
        for sh in slide.shapes:
            shape(sh)
        if slide.has_notes_slide:
            for p in slide.notes_slide.notes_text_frame.paragraphs:
                paragraph(p)
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def translated(src, fmt, translate=uk):
    engine = {"xlsx": engine_xlsx, "pptx": engine_pptx}[fmt]
    return ooxml_merge.merge(src, engine(ooxml_merge.prepare(src, fmt), translate), fmt,
                             "English", "Ukrainian")


class XlsxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = rich_xlsx()
        cls.res = translated(cls.src, "xlsx")
        cls.texts = xlsx_texts(cls.res.data)

    def test_simulated_engine_does_the_damage(self):
        with self.assertRaises(AssertionError):
            check_xlsx(self.src, engine_xlsx(self.src))

    def test_formulas_values_types_formatting_and_structure(self):
        check_xlsx(self.src, self.res.data)

    def test_texts_are_translated(self):
        self.assertEqual(self.texts["Pipes!A3"], "Позиція")
        self.assertEqual(self.texts["Pipes!A1"], "УК Bill of quantities: feedwater pipework")
        self.assertEqual(self.texts["Hidden data!A5"], "УК Inline note about welding")

    def test_numbers_and_codes_stored_as_text_are_untouched(self):
        for cell, value in (("B12", "0012"), ("C12", "1 234"), ("D12", "0.35"),
                            ("E12", "1RL21AA001")):
            self.assertEqual(self.texts[f"Pipes!{cell}"], value)

    def test_numbers_inside_texts_keep_the_spelling_of_the_source(self):
        self.assertEqual(self.texts["Pipes!A14"],
                         "Витрата 1 234 м3/год, витік 0.35 л/год, тиск 12.5 МПа")
        self.assertEqual(self.res.issues, [])

    def test_texts_used_by_formulas_and_lists_stay(self):
        self.assertEqual(self.texts["Pipes!E4"], "Accepted")
        self.assertEqual(self.texts["Pipes!E5"], "Rejected")
        self.assertEqual(self.texts["Summary!B1"], "Value")          # Limits[Value]
        self.assertEqual(self.texts["Summary!A1"], "Параметр")       # not used: translated
        self.assertEqual(self.res.kept_for_formulas, 3)
        self.assertIn("формули", self.res.warnings[0])

    def test_wildcard_criteria(self):
        src = edit_package(self.src, lambda n, t: t.replace(
            'COUNTIF(E4:E6,"Accepted")', 'COUNTIF(A4:A6,"*valve*")'))
        texts = xlsx_texts(translated(src, "xlsx").data)
        self.assertEqual(texts["Pipes!A5"], "Gate valve PN 16")
        self.assertTrue(texts["Pipes!A4"].startswith("УК "))

    def test_duplicate_table_headers_after_translation(self):
        """Excel needs unique names: both columns keep the source text."""
        src = edit_package(self.src, lambda n, t: t.replace("Limits[Value]", "B2"))
        res = translated(src, "xlsx", lambda t: "Значення" if t in ("Parameter", "Value")
                         else uk(t))
        check_xlsx(src, res.data)
        self.assertEqual(xlsx_texts(res.data)["Summary!A1"], "Parameter")

    def test_changed_number_is_reported(self):
        res = translated(self.src, "xlsx", lambda t: uk(t).replace("12,5", "125"))
        self.assertTrue(any("12.5" in w for w in res.warnings), res.warnings)

    def test_empty_translation_keeps_source_and_warns(self):
        res = translated(self.src, "xlsx", lambda t: "" if t == "Total" else uk(t))
        self.assertEqual(xlsx_texts(res.data)["Pipes!A7"], "Total")
        self.assertEqual(res.lost, 1)

    def test_structure_mismatch_gives_no_file(self):
        done = engine_xlsx(ooxml_merge.prepare(self.src, "xlsx"))
        ooxml_merge.merge(self.src, done, "xlsx")
        fewer = edit_package(done, lambda n, t: t.replace(
            "УК Total mass, kg</ns0:t></ns0:si><ns0:si>", "УК Total mass, kg</ns0:t>")
            if n.endswith("sharedStrings.xml") else t)
        for bad in (fewer, rich_pptx(), b"not a zip"):
            with self.assertRaises(Mismatch):
                ooxml_merge.merge(self.src, bad, "xlsx")

    def test_doctype_is_refused(self):
        bomb = edit_package(self.src, lambda n, t: t.replace(
            "<sst", '<!DOCTYPE sst [<!ENTITY a "x">]><sst') if "sharedStrings" in n else t)
        with self.assertRaises(Mismatch):
            ooxml_merge.prepare(bomb, "xlsx")


class PptxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = rich_pptx()
        cls.res = translated(cls.src, "pptx")

    def test_slides_images_tables_formatting_and_structure(self):
        check_pptx(self.src, self.res.data)

    def test_every_text_is_translated_in_place(self):
        a, b = pptx_paragraphs(self.src), pptx_paragraphs(self.res.data)
        self.assertEqual(len(a), len(b))
        for x, y in zip(a, b):
            if any(ch.isalpha() for ch in x):
                self.assertNotEqual(x, y)
            else:
                self.assertEqual(x, y)

    def test_mixed_formatting_and_spaces_between_runs(self):
        prs = Presentation(io.BytesIO(self.res.data))
        box = next(sh for s in prs.slides for sh in s.shapes if sh.name == "Mixed runs")
        runs = box.text_frame.paragraphs[0].runs
        bold = [r.text for r in runs if r.font.bold]
        self.assertEqual(bold, ["УК 12.5 MPa"])
        self.assertEqual(runs[2].text, " УК and the ")
        self.assertEqual([r.text for r in runs if r.font.italic], ["УК maximum"])

    def test_runs_split_by_spell_check_are_one_segment(self):
        """Runs that look the same go to the model as one text."""
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        p = slide.shapes.add_textbox(0, 0, 100, 100).text_frame.paragraphs[0]
        for n, text in enumerate(("Reactor ", "coolant ", "pump")):
            r = p.add_run()
            r.text = text
            r._r.get_or_add_rPr().set("lang", "en-US" if n else "en-GB")
        buf = io.BytesIO()
        prs.save(buf)
        seen = []
        res = translated(buf.getvalue(), "pptx", lambda t: seen.append(t) or uk(t))
        self.assertEqual(seen, ["Reactor coolant pump"])
        self.assertEqual(pptx_paragraphs(res.data), ["УК Reactor coolant pump"])

    def test_proofing_language_is_that_of_the_translation(self):
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        frame = slide.shapes.add_textbox(0, 0, 100, 100).text_frame
        for text, attrs in (("Reactor pump", {"lang": "en-US", "err": "1", "dirty": "0", "b": "1"}),
                            ("Valve", {}), ("1RL05AA001", {"lang": "en-US", "dirty": "0"}),
                            ("Pressure 5.75 MPa", {"lang": "en-US", "dirty": "0"})):
            r = frame.add_paragraph().add_run()
            r.text = text
            for k, v in attrs.items():
                r._r.get_or_add_rPr().set(k, v)
        buf = io.BytesIO()
        prs.save(buf)
        res = translated(buf.getvalue(), "pptx",
                         lambda t: "Тиск 6.00 МПа" if "5.75" in t else uk(t))
        runs = [r for p in Presentation(io.BytesIO(res.data)).slides[0].shapes[0].text_frame.paragraphs
                for r in p.runs]
        self.assertEqual([(r.text, dict(r._r.rPr.attrib)) for r in runs], [
            ("УК Reactor pump", {"lang": "uk-UA", "b": "1"}), ("УК Valve", {"lang": "uk-UA"}),
            # kept as in the source, together with its language
            ("1RL05AA001", {"lang": "en-US", "dirty": "0"}),
            ("Pressure 5.75 MPa", {"lang": "en-US", "dirty": "0"})])

    def test_every_language_of_the_page_has_a_tag(self):
        import translate_server
        self.assertEqual(set(ooxml_merge._PROOFING), set(translate_server.LANG_MAP))

    def test_missing_slide_gives_no_file(self):
        prs = Presentation(io.BytesIO(self.src))
        ids = prs.slides._sldIdLst
        ids.remove(ids[2])
        buf = io.BytesIO()
        prs.save(buf)
        with self.assertRaises(Mismatch):
            ooxml_merge.merge(self.src, buf.getvalue(), "pptx")

    def test_prepared_copy_never_leaks_into_the_result(self):
        self.assertNotIn(b'baseline="1"', b"".join(parts(self.res.data).values()))


class PackageTests(unittest.TestCase):
    def test_untouched_file_comes_back_unchanged(self):
        for fmt, src in (("xlsx", rich_xlsx()), ("pptx", rich_pptx())):
            res = translated(src, fmt, lambda t: t)
            self.assertEqual({k: v for k, v in parts(res.data).items() if "docProps" in k},
                             {k: v for k, v in parts(src).items() if "docProps" in k})
            self.assertIn("не змінився", " ".join(res.warnings))
            if fmt == "xlsx":
                check_package(src, res.data, _XLSX_TEXT)


if __name__ == "__main__":
    unittest.main()
