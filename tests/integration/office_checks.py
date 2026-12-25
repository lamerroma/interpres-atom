"""What a translated DOCX/XLSX/PPTX must have in common with its source.

Used by the tests with a simulated engine, with a real DocuTranslate and a
fake model, and by the live acceptance test with a real model: the checks do
not depend on the wording of the translation.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile

from lxml import etree
from openpyxl import load_workbook
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from text_adapter import quantities
from text_adapter.checks import compare

# parts that hold translatable text; every other part must be byte-identical
_XLSX_TEXT = re.compile(r"xl/(sharedStrings|tables/[^/]+|drawings/drawing\d+)\.xml")
_PPTX_TEXT = re.compile(r"ppt/(slides|notesSlides|slideLayouts|slideMasters)/[^/]+\.xml")
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Ignorable"


def parts(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert zf.testzip() is None
        return {i.filename: zf.read(i) for i in zf.infolist()}


def check_package(src: bytes, out: bytes, text_parts) -> None:
    a, b = parts(src), parts(out)
    assert list(a) == list(b), "parts were added, removed or reordered"
    for name, body in b.items():
        if not name.endswith((".xml", ".rels")):
            assert body == a[name], f"{name} changed"
            continue
        root = etree.fromstring(body)
        # Excel and PowerPoint call the file damaged if a prefix listed in
        # mc:Ignorable is not declared
        for el in root.iter():
            for prefix in (el.get(_MC) or "").split():
                assert prefix in el.nsmap, f"{name}: undeclared prefix {prefix}"
        inline = name.startswith("xl/worksheets/") and b"inlineStr" in a[name]
        if not text_parts.fullmatch(name) and not inline:
            assert body == a[name], f"{name} changed"


# ── DOCX ────────────────────────────────────────────────────────────────────
_DOCX_TEXT = re.compile(r"word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml")
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_paragraphs(data: bytes, part: str = "word/document.xml") -> list[str]:
    """Texts of all paragraphs, also in tables and text boxes."""
    root, space = etree.fromstring(parts(data)[part]), {_W + "tab": "\t", _W + "br": "\n"}
    return ["".join(space.get(t.tag, t.text or "") for t in p.iter(_W + "t", *space)
                    if next(t.iterancestors(_W + "p")) is p) for p in root.iter(_W + "p")]


def _skeleton(body: bytes) -> bytes:
    """The part without the letters: every element and property that is left
    must be the one of the source.  Proofing data belongs to the letters: the
    language of a run and the marks of mistakes."""
    root = etree.fromstring(body)
    for el in list(root.iter(_W + "lang", _W + "proofErr")):
        props = el.getparent()
        props.remove(el)
        if props.tag == _W + "rPr" and not len(props):
            props.getparent().remove(props)
    for el in list(root.iter(_W + "t", _W + "noBreakHyphen", _W + "softHyphen")):
        if el.tag == _W + "t":
            el.text = None
            el.attrib.clear()
        else:                             # part of a word that was translated
            el.getparent().remove(el)
    return etree.tostring(root, method="c14n")


def spelled_numbers(text: str) -> list[str]:
    """Numbers exactly as written; units may be translated ("m3/h", "м3/год")."""
    return sorted(m.group(0) for m in quantities.NUM.finditer(quantities.blank_units(text)))


def _settings(body: bytes) -> bytes:
    """The settings without the note that the text has been proofread."""
    root = etree.fromstring(body)
    for el in root.findall(_W + "proofState"):
        root.remove(el)
    return etree.tostring(root, method="c14n")


def check_docx(src: bytes, out: bytes) -> None:
    check_package(src, out, re.compile(_DOCX_TEXT.pattern + r"|word/settings\.xml"))
    a, b = parts(src), parts(out)
    assert _settings(a["word/settings.xml"]) == _settings(b["word/settings.xml"])
    for name in filter(_DOCX_TEXT.fullmatch, a):
        assert _skeleton(a[name]) == _skeleton(b[name]), f"{name}: structure or format changed"
        for x, y in zip(docx_paragraphs(src, name), docx_paragraphs(out, name)):
            assert spelled_numbers(x) == spelled_numbers(y), (x, y)
            issues = compare(x, y, "English", "Ukrainian")
            assert not issues.count, (x, y, issues)


# ── XLSX ────────────────────────────────────────────────────────────────────
def _style(c) -> tuple:
    return (c.number_format, repr(c.font), repr(c.fill), repr(c.border),
            repr(c.alignment), repr(c.protection))


def xlsx_texts(data: bytes) -> dict[str, str]:
    wb = load_workbook(io.BytesIO(data))
    return {f"{ws.title}!{c.coordinate}": c.value for ws in wb for row in ws for c in row
            if c.data_type == "s" and c.value is not None}


def check_xlsx(src: bytes, out: bytes) -> None:
    check_package(src, out, _XLSX_TEXT)
    a, b = load_workbook(io.BytesIO(src)), load_workbook(io.BytesIO(out))
    assert a.sheetnames == b.sheetnames
    assert {k: v.attr_text for k, v in a.defined_names.items()} == \
           {k: v.attr_text for k, v in b.defined_names.items()}
    formulas = numbers = 0
    for x, y in zip(a, b):
        assert (x.sheet_state, x.dimensions, x.freeze_panes, x.print_area,
                x.page_setup.orientation) == (y.sheet_state, y.dimensions, y.freeze_panes,
                                              y.print_area, y.page_setup.orientation)
        assert sorted(map(str, x.merged_cells.ranges)) == sorted(map(str, y.merged_cells.ranges))
        for dims in ("column_dimensions", "row_dimensions"):
            p, q = getattr(x, dims), getattr(y, dims)
            assert {k: (getattr(v, "width", None), getattr(v, "height", None), v.hidden)
                    for k, v in p.items()} == \
                   {k: (getattr(v, "width", None), getattr(v, "height", None), v.hidden)
                    for k, v in q.items()}
        assert [(str(r.sqref), [c.formula for c in r.rules]) for r in x.conditional_formatting] \
            == [(str(r.sqref), [c.formula for c in r.rules]) for r in y.conditional_formatting]
        assert [(v.type, v.formula1, str(v.sqref)) for v in x.data_validations.dataValidation] \
            == [(v.type, v.formula1, str(v.sqref)) for v in y.data_validations.dataValidation]
        assert len(x._images) == len(y._images) and len(x._charts) == len(y._charts)
        for row, row_out in zip(x.iter_rows(), y.iter_rows()):
            for c, d in zip(row, row_out):
                at = f"{x.title}!{c.coordinate}"
                assert c.data_type == d.data_type, f"{at}: cell type changed"
                assert _style(c) == _style(d), f"{at}: formatting changed"
                assert (c.comment and c.comment.text) == (d.comment and d.comment.text), at
                if c.data_type != "s":
                    assert c.value == d.value, f"{at}: value changed"
                    formulas += c.data_type == "f"
                    numbers += c.data_type == "n" and c.value is not None
                elif c.value is not None and not re.search(r"[^\W\d_]", c.value):
                    assert c.value == d.value, f"{at}: number stored as text changed"
        assert list(x.tables) == list(y.tables)
        for t in y.tables.values():
            assert t.ref == x.tables[t.name].ref
            header = [c.value for c in y[t.ref][0]]
            assert [c.name for c in t.tableColumns] == header, "table header differs"
            assert len({h.casefold() for h in header}) == len(header)
    columns = {c.name for ws in b for t in ws.tables.values() for c in t.tableColumns}
    for ws in b:
        for row in ws.iter_rows():
            for c in row:
                if c.data_type == "f":
                    for ref in re.findall(r"\w\[([^\[\]#]+)\]", str(c.value)):
                        assert ref in columns, f"{c.value}: no such table column"
    assert formulas and numbers


# ── PPTX ────────────────────────────────────────────────────────────────────
def _shapes(shapes):
    for sh in shapes:
        yield sh
        if sh.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shapes(sh.shapes)


def _run(r) -> tuple:
    color = r.font.color
    return (r.font.name, r.font.size, r.font.bold, r.font.italic, r.font.underline,
            str(color.rgb) if color is not None and color.type is not None else None)


def _frame(tf) -> list:
    return [tf.auto_size, tf.word_wrap,
            [(p.alignment, p.level, [_run(r) for r in p.runs]) for p in tf.paragraphs]]


def _describe(sh) -> dict:
    d = {"type": sh.shape_type, "name": sh.name,
         "box": (sh.left, sh.top, sh.width, sh.height)}
    if sh.shape_type == MSO_SHAPE_TYPE.PICTURE:
        d["image"] = hashlib.sha256(sh.image.blob).hexdigest()
    if sh.has_text_frame:
        d["text"] = _frame(sh.text_frame)
    if getattr(sh, "has_table", False) and sh.has_table:
        t = sh.table
        d["table"] = [[c.width for c in t.columns], [r.height for r in t.rows],
                      [[(c.is_merge_origin, c.is_spanned, c.fill.type, _frame(c.text_frame))
                        for c in r.cells] for r in t.rows]]
    if getattr(sh, "has_chart", False) and sh.has_chart:
        d["chart"] = [(p.categories[0], [list(s.values) for s in p.series])
                      for p in sh.chart.plots]
    return d


def pptx_paragraphs(data: bytes) -> list[str]:
    """Texts of the slides and notes in the order of the presentation."""
    out = []
    for slide in Presentation(io.BytesIO(data)).slides:
        for sh in _shapes(slide.shapes):
            frames = [sh.text_frame] if sh.has_text_frame else []
            if getattr(sh, "has_table", False) and sh.has_table:
                frames = [c.text_frame for r in sh.table.rows for c in r.cells]
            out += [p.text for f in frames for p in f.paragraphs]
        if slide.has_notes_slide:
            out += [p.text for p in slide.notes_slide.notes_text_frame.paragraphs]
    return out


def check_pptx(src: bytes, out: bytes) -> None:
    check_package(src, out, _PPTX_TEXT)
    a, b = Presentation(io.BytesIO(src)), Presentation(io.BytesIO(out))
    assert (a.slide_width, a.slide_height) == (b.slide_width, b.slide_height)
    assert len(a.slides) == len(b.slides)
    assert [(s.slide_id, s.part.partname, s.slide_layout.name, s._element.get("show"),
             s.has_notes_slide) for s in a.slides] == \
           [(s.slide_id, s.part.partname, s.slide_layout.name, s._element.get("show"),
             s.has_notes_slide) for s in b.slides]
    for n, (x, y) in enumerate(zip(a.slides, b.slides), 1):
        left, right = [list(map(_describe, _shapes(s.shapes))) for s in (x, y)]
        assert len(left) == len(right), f"slide {n}: number of shapes changed"
        for p, q in zip(left, right):
            assert p == q, f"slide {n}, {p['name']}: structure or formatting changed"


def number_issues(pairs) -> list:
    return [i for i in (compare(s, o, "English", "Ukrainian") for s, o in pairs) if i.count]
