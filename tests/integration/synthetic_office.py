"""Synthetic XLSX and PPTX files with everything the engines must keep.

No real documents.  ``rich_xlsx`` and ``rich_pptx`` return the package bytes;
the constants name the cells and texts the tests look at.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import re
import zipfile

from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image as XlImage
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table, TableStyleInfo
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_AUTO_SIZE, PP_ALIGN
from pptx.util import Inches, Pt

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP8z8DAwMDAxMDAwMDA"
    "AAANHQEDasKb6QAAAABJRU5ErkJggg==")


# ── XLSX ────────────────────────────────────────────────────────────────────
def rich_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Pipes"
    ws["A1"] = "Bill of quantities: feedwater pipework"
    ws.merge_cells("A1:F1")
    ws["A1"].font = Font(name="Arial", size=14, bold=True, color="FF1F4E79")
    ws["A1"].alignment = Alignment(horizontal="center", wrap_text=True)
    thin = Side(style="thin", color="FF000000")
    for c, title in enumerate(("Item", "Quantity", "Unit mass, kg", "Total mass, kg",
                               "Status", "Checked on"), 1):
        cell = ws.cell(3, c, title)
        cell.font = Font(bold=True, italic=True)
        cell.fill = PatternFill("solid", fgColor="FFFFE699")
        cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
    rows = [("Carbon steel pipe DN 300", 1234, 12.5, "Accepted", dt.date(2026, 12, 17)),
            ("Gate valve PN 16", 4, 0.35, "Rejected", dt.date(2026, 12, 18)),
            ("Welding elbow 90 degrees", 1250.75, 15.7, "Accepted", dt.date(2026, 12, 19))]
    for r, (item, qty, mass, status, day) in enumerate(rows, 4):
        ws.cell(r, 1, item)
        ws.cell(r, 2, qty).number_format = "#,##0.00"
        ws.cell(r, 3, mass).number_format = "0.000"
        ws.cell(r, 4, f"=B{r}*C{r}").number_format = '#,##0.0" kg"'
        ws.cell(r, 5, status)
        ws.cell(r, 6, day).number_format = "yyyy-mm-dd"
    ws["A7"] = "Total"
    ws["A7"].alignment = Alignment(text_rotation=45)
    ws["B7"] = "=SUM(B4:B6)"
    ws["D7"] = "=SUM(D4:D6)"
    ws["E7"] = '=COUNTIF(E4:E6,"Accepted")'            # compares with cell texts
    ws["D8"] = '=IF(E4="Accepted",D7*TaxRate,0)'
    ws["D9"] = "=D7+Summary!B2"
    ws["A10"], ws["B10"] = "Leak test passed", True
    ws["A11"], ws["B11"] = "Division check", "=1/0"
    # numbers and codes stored as text must stay exactly as they are
    ws["A12"], ws["B12"] = "Text values", "0012"
    ws["C12"], ws["D12"], ws["E12"] = "1 234", "0.35", "1RL21AA001"
    ws["A13"] = CellRichText("Design pressure ", TextBlock(InlineFont(b=True), "12.5 MPa"),
                             " at the inlet")
    ws["A14"] = "Flow 1 234 m3/h, leak rate 0.35 l/h, pressure 12.5 MPa"
    ws.merge_cells("B16:C17")
    ws["B16"] = "Approved by the chief engineer"
    ws["A10"].comment = Comment("Checked by the commissioning team", "QA")
    ws.freeze_panes = "B4"
    ws.column_dimensions["A"].width = 41.5
    ws.column_dimensions["C"].hidden = True
    ws.row_dimensions[3].height = 33
    ws.conditional_formatting.add("B4:B6", CellIsRule(operator="greaterThan", formula=["1000"],
                                                      fill=PatternFill("solid", bgColor="FFFFC7CE")))
    dv = DataValidation(type="list", formula1='"Accepted,Rejected"', allow_blank=True)
    dv.add("E4:E6")
    ws.add_data_validation(dv)
    ws.add_image(XlImage(io.BytesIO(PNG)), "H3")
    chart = BarChart()
    chart.add_data(Reference(ws, min_col=2, min_row=3, max_row=6), titles_from_data=True)
    ws.add_chart(chart, "H8")
    ws.print_area = "A1:F17"
    ws.page_setup.orientation = "landscape"

    s = wb.create_sheet("Summary")
    s["A1"], s["B1"] = "Parameter", "Value"
    s["A2"], s["B2"] = "Reserve mass", 100
    s["A3"], s["B3"] = "Design temperature", -40
    s["A4"], s["B4"] = "Share of rejected items", 0.0123
    s["B4"].number_format = "0.00%"
    s["D1"] = "=SUM(Limits[Value])"                    # structured reference
    s["E1"] = "=Pipes!D7/B2"
    t = Table(displayName="Limits", ref="A1:B4")
    t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium9", showRowStripes=True)
    s.add_table(t)

    h = wb.create_sheet("Hidden data")
    h["A1"] = "Internal coefficients"
    h["A2"] = 3.14159
    h.sheet_state = "hidden"
    wb.create_sheet("Empty")
    wb.defined_names["TaxRate"] = DefinedName("TaxRate", attr_text="'Hidden data'!$A$2")
    wb.properties.title = "Synthetic workbook"
    buf = io.BytesIO()
    wb.save(buf)
    return _like_excel(buf.getvalue())


def _like_excel(data: bytes) -> bytes:
    """Add what Excel writes and openpyxl does not: ``mc:Ignorable`` with extra
    namespaces, revision ids, an ``inlineStr`` cell."""
    ns = ('xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
          'mc:Ignorable="x14ac xr xr2 xr3" '
          'xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac" '
          'xmlns:xr="http://schemas.microsoft.com/office/spreadsheetml/2014/revision" '
          'xmlns:xr2="http://schemas.microsoft.com/office/spreadsheetml/2015/revision2" '
          'xmlns:xr3="http://schemas.microsoft.com/office/spreadsheetml/2016/revision3" '
          'xr:uid="{00000000-0001-0000-0000-000000000000}"')

    def edit(name: str, text: str) -> str:
        if name.startswith("xl/worksheets/sheet"):
            text = re.sub(r"<worksheet\b", "<worksheet " + ns, text, count=1)
        if name.startswith("xl/tables/"):
            text = re.sub(r"<table\b", "<table " + ns, text, count=1)
        if name == "xl/worksheets/sheet3.xml":
            text = text.replace("</sheetData>", '<row r="5"><c r="A5" t="inlineStr"><is><t>'
                                "Inline note about welding</t></is></c></row></sheetData>")
        return text
    return edit_package(_share_strings(data), edit)


def _share_strings(data: bytes) -> bytes:
    """Move inline strings to ``xl/sharedStrings.xml``, as Excel stores them
    (some openpyxl builds write every string inline)."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        if "xl/sharedStrings.xml" in zf.namelist():
            return data
    found: list[str] = []

    def share(m) -> str:
        if m["si"] not in found:
            found.append(m["si"])
        return f'<c{m["a"]} t="s"{m["b"]}><v>{found.index(m["si"])}</v></c>'

    def edit(name: str, text: str) -> str:
        if name.startswith("xl/worksheets/sheet"):
            text = re.sub(r'<c(?P<a>[^>]*?) t="inlineStr"(?P<b>[^>]*)><is>(?P<si>.*?)</is></c>',
                          share, text, flags=re.DOTALL)
        elif name == "[Content_Types].xml":
            text = text.replace("</Types>", '<Override PartName="/xl/sharedStrings.xml" '
                                'ContentType="application/vnd.openxmlformats-officedocument.'
                                'spreadsheetml.sharedStrings+xml"/></Types>')
        elif name == "xl/_rels/workbook.xml.rels":
            text = text.replace("</Relationships>", '<Relationship Id="rIdStrings" Type="http://'
                                'schemas.openxmlformats.org/officeDocument/2006/relationships/'
                                'sharedStrings" Target="sharedStrings.xml"/></Relationships>')
        return text

    data = edit_package(data, edit)
    return edit_package(data, lambda _name, text: text, add={
        "xl/sharedStrings.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + "".join(f"<si>{x}</si>" for x in found) + "</sst>"})


def edit_package(data: bytes, edit, add: dict | None = None) -> bytes:
    """Copy a package; ``edit(name, text) -> text`` for its XML parts."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, \
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            body = src.read(item)
            if item.filename.endswith((".xml", ".rels")):
                body = edit(item.filename, body.decode("utf-8")).encode("utf-8")
            dst.writestr(item, body)
        for name, text in (add or {}).items():
            dst.writestr(name, text)
    return out.getvalue()


# ── PPTX ────────────────────────────────────────────────────────────────────
def rich_pptx() -> bytes:
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)

    s1 = prs.slides.add_slide(prs.slide_layouts[0])
    s1.shapes.title.text = "Reactor building: construction progress"
    s1.placeholders[1].text = "Synthetic report, 2026-12-17"
    s1.notes_slide.notes_text_frame.text = "Remind the audience about the 12.5 MPa test."

    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    s2.shapes.title.text = "Main results"
    tf = s2.placeholders[1].text_frame
    tf.text = "Concrete placed: 1 234 m3"
    for level, text in ((1, "Class C30/37, reinforcement A500C"), (2, "Leak rate 0.35 l/h")):
        p = tf.add_paragraph()
        p.text, p.level = text, level

    s3 = prs.slides.add_slide(prs.slide_layouts[6])
    box = s3.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1.5))
    box.name = "Mixed runs"
    box.text_frame.auto_size = MSO_AUTO_SIZE.NONE
    p = box.text_frame.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    for text, style in (("The design pressure is ", {}), ("12.5 MPa", {"bold": True}),
                        (" and the ", {}), ("maximum", {"italic": True}),
                        (" flow is ", {}), ("1 234 m3/h", {"underline": True}),
                        (" in red", {"color": RGBColor(0xC0, 0, 0)}),
                        (" large", {"size": Pt(28)})):
        r = p.add_run()
        r.text = text
        r.font.name = "Arial"
        for key in ("bold", "italic", "underline", "size"):
            if key in style:
                setattr(r.font, key, style[key])
        if "color" in style:
            r.font.color.rgb = style["color"]
    pic = s3.shapes.add_picture(io.BytesIO(PNG), Inches(8), Inches(1), Inches(2), Inches(2))
    pic.name = "Site photo"
    shape = s3.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(1), Inches(4),
                                Inches(3), Inches(1))
    shape.text_frame.text = "Primary circuit"
    shape.fill.solid()
    shape.fill.fore_color.rgb = RGBColor(0x1F, 0x4E, 0x79)
    group = s3.shapes.add_group_shape()
    inner = group.shapes.add_textbox(Inches(6), Inches(5), Inches(3), Inches(1))
    inner.text_frame.text = "Grouped caption"

    s4 = prs.slides.add_slide(prs.slide_layouts[5])
    s4.shapes.title.text = "Equipment table"
    table = s4.shapes.add_table(4, 3, Inches(1), Inches(2), Inches(9), Inches(3)).table
    for r, row in enumerate((("Equipment", "Quantity", "Pressure"), ("Pump", "4", "12.5 MPa"),
                             ("Valve DN 300", "1 234", "0.35 MPa"), ("Total for the unit", "", ""))):
        for c, text in enumerate(row):
            table.cell(r, c).text = text
    table.cell(3, 0).merge(table.cell(3, 2))
    table.columns[0].width = Inches(5)
    table.cell(0, 0).fill.solid()
    table.cell(0, 0).fill.fore_color.rgb = RGBColor(0xFF, 0xE6, 0x99)

    s5 = prs.slides.add_slide(prs.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["Q1", "Q2"]
    data.add_series("Concrete", (1234, 1250.5))
    s5.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(6),
                        Inches(4), data)
    s5._element.set("show", "0")                        # hidden slide
    # slide order differs from the part names (slide1.xml, slide2.xml, ...)
    ids = prs.slides._sldIdLst
    ids.insert(1, ids[3])
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()
