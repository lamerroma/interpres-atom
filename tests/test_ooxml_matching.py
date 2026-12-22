"""A translation is attributed by the id of its text and the address of its
cell, never by the order of XML nodes.  Whatever cannot be attributed with
certainty gives no document.  Synthetic files only."""
import io
import re
import unittest

from lxml import etree
from pptx import Presentation

from adapters import ooxml_merge
from adapters.ooxml_merge import Mismatch
from tests.integration.office_checks import pptx_paragraphs, xlsx_texts
from tests.integration.synthetic_office import  edit_package, rich_pptx, rich_xlsx
from tests.test_ooxml_merge import engine_pptx, engine_xlsx, translated
from tests.test_xlsx_formulas import workbook

S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
SST = "xl/sharedStrings.xml"
SHEET = "xl/worksheets/sheet1.xml"


def edited(data, part, change):
    """``change(root)`` applied to one XML part."""
    def edit(name, text):
        if name != part:
            return text
        root = etree.fromstring(text.encode())
        change(root)
        return etree.tostring(root, encoding="unicode")
    return edit_package(data, edit)


class XlsxMatchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = workbook({"B2": "Accepted"})
        cls.engine = engine_xlsx(ooxml_merge.prepare(cls.src, "xlsx"))
        cls.good = xlsx_texts(ooxml_merge.merge(cls.src, cls.engine, "xlsx").data)

    def merge(self, result):
        return xlsx_texts(ooxml_merge.merge(self.src, result, "xlsx").data)

    def refused(self, result):
        with self.assertRaises(Mismatch):
            ooxml_merge.merge(self.src, result, "xlsx")

    @staticmethod
    def reverse(root):
        root[:] = root[::-1]

    def test_normal_result(self):
        self.assertEqual(self.good["Data!A2"], "УК Gate valve")
        self.assertEqual(self.good["Data!B2"], "УК Accepted")

    def test_shared_strings_in_another_order_with_new_indexes(self):
        """The same cells show the same strings, so this is a correct file; by
        the order of the nodes every cell would get a foreign text."""
        def remap(root):
            for c in root.iter(S + "c"):
                if c.get("t") == "s":
                    v = c.find(S + "v")
                    v.text = str(3 - int(v.text))
        out = edited(edited(self.engine, SST, self.reverse), SHEET, remap)
        self.assertEqual(xlsx_texts(out)["Data!A2"], "УК Gate valve")
        self.assertEqual(self.merge(out), self.good)

    def test_shared_strings_in_another_order_with_old_indexes(self):
        """Every id is there once, but the cells show other texts."""
        self.refused(edited(self.engine, SST, self.reverse))

    def test_cells_with_swapped_strings(self):
        def swap(root):
            a, b = (root.find(f".//{S}c[@r='{r}']/{S}v") for r in ("A2", "A3"))
            a.text, b.text = b.text, a.text
        self.refused(edited(self.engine, SHEET, swap))

    def test_moved_missing_and_repeated_cells(self):
        def cell(root):
            return root.find(f".//{S}c[@r='A3']")
        self.refused(edited(self.engine, SHEET, lambda r: cell(r).set("r", "C3")))
        self.refused(edited(self.engine, SHEET, lambda r: cell(r).getparent().remove(cell(r))))
        self.refused(edited(self.engine, SHEET, lambda r: cell(r).set("r", "A2")))

    def test_lost_repeated_and_foreign_ids(self):
        ids = '[@iaid]'
        def lose(root):
            del root.find(f".//{S}t{ids}").attrib["iaid"]
        def repeat(root):
            a, b = root.findall(f".//{S}t{ids}")[:2]
            b.set("iaid", a.get("iaid"))
        def drop(root):
            root.remove(root[0])
        def split(root):
            root[0].append(etree.fromstring(f'<t xmlns="{S[1:-1]}">extra</t>'))
        for change in (lose, repeat, drop, split):
            with self.subTest(change.__name__):
                self.refused(edited(self.engine, SST, change))
        other = workbook({"B2": "Rejected"})             # same shape, other document
        self.refused(engine_xlsx(ooxml_merge.prepare(other, "xlsx")))

    def test_text_where_none_was_sent(self):
        src = workbook({"C1": "=LEN(A1)"})
        out = engine_xlsx(ooxml_merge.prepare(src, "xlsx"))
        bad = edited(out, SST, lambda r: setattr(r[0].find(S + "t"), "text", "Прийнято"))
        with self.assertRaises(Mismatch):
            ooxml_merge.merge(src, bad, "xlsx")

    def test_source_with_a_repeated_address_is_refused_before_translation(self):
        for a, b in (('r="A3"', 'r="A2"'), ('<row r="3"', '<row r="2"')):
            src = edit_package(self.src, lambda n, t: t.replace(a, b) if n == SHEET else t)
            with self.assertRaises(Mismatch):
                ooxml_merge.prepare(src, "xlsx")
        src = edited(self.src, SHEET,
                     lambda r: setattr(r.find(f".//{S}c[@r='A3']/{S}v"), "text", "99"))
        with self.assertRaises(Mismatch):
            translated(src, "xlsx")

    def test_source_without_addresses(self):
        """Addresses are optional in the format; the place gives them."""
        src = edit_package(self.src, lambda n, t: re.sub(r'(<(?:c|row)) r="\w+"', r"\1", t)
                           if n == SHEET else t)
        self.assertNotIn('r="A1"', str(part_of(src, SHEET)))
        self.assertIn("УК Gate valve".encode(), part_of(translated(src, "xlsx").data, SST))

    def test_inline_strings_and_text_boxes(self):
        src = rich_xlsx()
        out = engine_xlsx(ooxml_merge.prepare(src, "xlsx"))
        inline = next(n for n in names(out) if n.startswith("xl/worksheets/")
                      and b"inlineStr" in part_of(out, n))

        def swap(root):
            del root.find(f".//{S}is//{S}t").attrib["iaid"]
        with self.assertRaises(Mismatch):
            ooxml_merge.merge(src, edited(out, inline, swap), "xlsx")

    def test_ids_do_not_reach_the_document(self):
        for fmt, src in (("xlsx", rich_xlsx()), ("pptx", rich_pptx())):
            data = translated(src, fmt).data
            self.assertFalse([n for n in names(data) if b"iaid" in part_of(data, n)])


class PptxMatchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = rich_pptx()
        cls.engine = engine_pptx(ooxml_merge.prepare(cls.src, "pptx"))
        cls.good = pptx_paragraphs(ooxml_merge.merge(cls.src, cls.engine, "pptx").data)

    def refused(self, result):
        with self.assertRaises(Mismatch):
            ooxml_merge.merge(self.src, result, "pptx")

    def slides(self):
        return [n for n in names(self.engine) if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]

    def test_swapped_slides(self):
        """Also when both slides have the same number of paragraphs."""
        def swap(root):
            ids = root.find(P + "sldIdLst")
            ids[:] = ids[::-1]
        self.refused(edited(self.engine, "ppt/presentation.xml", swap))

        prs = Presentation()
        for text in ("Reactor", "Turbine"):
            slide = prs.slides.add_slide(prs.slide_layouts[6])
            slide.shapes.add_textbox(0, 0, 9, 9).text_frame.text = text
        buf = io.BytesIO()
        prs.save(buf)
        src = buf.getvalue()
        out = engine_pptx(ooxml_merge.prepare(src, "pptx"))
        self.assertEqual(pptx_paragraphs(ooxml_merge.merge(src, out, "pptx").data),
                         ["УК Reactor", "УК Turbine"])
        with self.assertRaises(Mismatch):
            ooxml_merge.merge(src, edited(out, "ppt/presentation.xml", swap), "pptx")

    def test_shapes_in_another_order(self):
        """Texts follow their ids: by order they would change places."""
        def reverse(root):
            tree = root.find(f".//{P}spTree")
            tree[2:] = tree[:1:-1]
        out = self.engine
        for name in self.slides():
            out = edited(out, name, reverse)
        self.assertNotEqual(pptx_paragraphs(out), pptx_paragraphs(self.engine))
        res = ooxml_merge.merge(self.src, out, "pptx")
        self.assertEqual(pptx_paragraphs(res.data), self.good)

    def test_lost_and_repeated_ids_and_moved_runs(self):
        def lose(root):
            del root.find(f".//{A}t[@iaid]").attrib["iaid"]
        def repeat(root):
            a, b = root.findall(f".//{A}t[@iaid]")[:2]
            b.set("iaid", a.get("iaid"))
        def drop(root):
            p = root.find(f".//{A}t").getparent().getparent()
            p.getparent().remove(p)
        name = next(n for n in self.slides()
                    if part_of(self.engine, n).count(b"iaid") > 2)
        for change in (lose, repeat, drop):
            with self.subTest(change.__name__):
                self.refused(edited(self.engine, name, change))


def part_of(data, name):
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return zf.read(name)


def names(data):
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return zf.namelist()


if __name__ == "__main__":
    unittest.main()
