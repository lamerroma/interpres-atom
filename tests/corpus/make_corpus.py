"""Generate the synthetic test documents in tests/corpus/.

All content is invented for testing (no real project data) and is released
with the project under AGPL-3.0-or-later.  Run from the repository root:

    python tests/corpus/make_corpus.py

Documents cover: headings, styled runs, tables with numbers and units,
lists, an OMML equation, an embedded image, header/footer (DOCX); formulas,
number formats, merged cells, two sheets (XLSX); title/bullets/table/notes
(PPTX); text-layer PDF with table and formula lines.
"""

from __future__ import annotations

import io
import os
from copy import deepcopy

HERE = os.path.dirname(os.path.abspath(__file__))

PARAMS = [
    ("Thermal power", "3000", "MW"),
    ("Electric power (gross)", "1000", "MW"),
    ("Primary circuit pressure", "15.7", "MPa"),
    ("Coolant inlet temperature", "289", "°C"),
    ("Coolant outlet temperature", "320", "°C"),
    ("Boric acid concentration (max)", "16", "g/kg"),
    ("Dose rate at controlled area boundary", "2.5", "µSv/h"),
]


def _png_bytes() -> bytes:
    import pymupdf

    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 60), False)
    pix.clear_with(0xDDE6F0)
    for x in range(10, 110):
        for y in (20, 40):
            pix.set_pixel(x, y, (30, 60, 120))
    return pix.tobytes("png")


# ── DOCX ─────────────────────────────────────────────────────────────────────
def make_docx(path: str) -> None:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import parse_xml
    from docx.shared import Pt, RGBColor, Cm

    doc = Document()
    sec = doc.sections[0]
    sec.header.paragraphs[0].text = "Unit 3 — Technical Specification TS-03-RX-001, Rev. 3"
    sec.footer.paragraphs[0].text = "Synthetic test document. Not for construction."

    doc.add_heading("1. Reactor Coolant System", level=1)
    p = doc.add_paragraph("The ")
    p.add_run("reactor pressure vessel").bold = True
    p.add_run(" is designed for an internal pressure of ")
    r = p.add_run("17.6 MPa")
    r.italic = True
    p.add_run(" and a temperature of 350 °C. Each of the four ")
    r = p.add_run("steam generators")
    r.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
    p.add_run(" transfers heat from the primary circuit to the secondary circuit.")

    doc.add_heading("1.1 Main parameters", level=2)
    table = doc.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    hdr = table.rows[0].cells
    for cell, text in zip(hdr, ("Parameter", "Value", "Unit")):
        cell.text = text
        cell.paragraphs[0].runs[0].bold = True
    for name, value, unit in PARAMS:
        row = table.add_row().cells
        row[0].text, row[1].text, row[2].text = name, value, unit
        row[1].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT

    doc.add_heading("1.2 Requirements", level=2)
    for text in (
        "The emergency core cooling system must start within 30 seconds after the loss-of-coolant signal.",
        "All welds of the primary circuit piping are subject to 100 % non-destructive testing.",
        "The isolation valves close automatically when the pressure drops below 12.7 MPa.",
    ):
        doc.add_paragraph(text, style="List Number")

    doc.add_heading("1.3 Heat flux", level=2)
    doc.add_paragraph("The heat flux through the wall is calculated by formula (7):")
    omml = (
        '<m:oMathPara xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        "<m:oMath><m:r><m:t>q</m:t></m:r><m:r><m:t>=</m:t></m:r>"
        "<m:f><m:num><m:r><m:t>λ</m:t></m:r></m:num><m:den><m:r><m:t>δ</m:t></m:r></m:den></m:f>"
        "<m:r><m:t>·ΔT</m:t></m:r></m:oMath></m:oMathPara>"
    )
    eq_par = doc.add_paragraph()
    eq_par._p.append(parse_xml(omml))
    doc.add_paragraph(
        "where λ = 16 W/(m·K) is the thermal conductivity of steel, δ = 0.2 m is the wall "
        "thickness and ΔT = 31 K is the temperature difference."
    )

    doc.add_heading("2. Building Structures", level=1)
    doc.add_paragraph(
        "The foundation slab is made of reinforced concrete of class C30/37 with a thickness "
        "of 2.4 m. Rebar of grade A500C with a diameter of 32 mm is placed at a spacing of 200 mm."
    )
    doc.add_picture(io.BytesIO(_png_bytes()), width=Cm(6))
    cap = doc.add_paragraph("Figure 1 — Reinforcement layout, section A-A (schematic).")
    cap.runs[0].font.size = Pt(9)
    cap.runs[0].italic = True
    doc.add_paragraph(
        "Formwork may be removed after the concrete reaches 70 % of its design strength. "
        "See drawing 03-KZ-112, sheet 12, Rev. 3."
    )
    doc.core_properties.author = "Interpres Atom test corpus"
    doc.core_properties.title = "Synthetic technical specification"
    doc.save(path)


# ── XLSX ─────────────────────────────────────────────────────────────────────
def make_xlsx(path: str) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Bill of quantities"
    ws["A1"] = "Bill of quantities — Auxiliary building, foundation works"
    ws.merge_cells("A1:F1")
    ws["A1"].font = Font(bold=True, size=13)
    ws["A1"].alignment = Alignment(horizontal="center")
    headers = ["No.", "Description of works", "Unit", "Quantity", "Unit price, UAH", "Amount, UAH"]
    ws.append([])
    ws.append(headers)
    for cell in ws[3]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDE6F0")
    rows = [
        ("Excavation of soil with removal to dump", "m³", 4820, 185.40),
        ("Concrete preparation C8/10, thickness 100 mm", "m³", 96.5, 3120.00),
        ("Reinforced concrete foundation slab C30/37", "m³", 1250, 5480.75),
        ("Reinforcement A500C, Ø32 mm", "t", 148.5, 42300.00),
        ("Waterproofing of foundation slab", "m²", 965, 410.20),
        ("Installation and removal of formwork", "m²", 312, 690.00),
    ]
    for i, (desc, unit, qty, price) in enumerate(rows, start=1):
        r = 3 + i
        ws.append([i, desc, unit, qty, price, f"=D{r}*E{r}"])
        ws[f"D{r}"].number_format = "#,##0.0"
        ws[f"E{r}"].number_format = "#,##0.00"
        ws[f"F{r}"].number_format = "#,##0.00"
    total_row = 3 + len(rows) + 1
    ws[f"B{total_row}"] = "Total, excluding VAT"
    ws[f"B{total_row}"].font = Font(bold=True)
    ws[f"F{total_row}"] = f"=SUM(F4:F{total_row - 1})"
    ws[f"F{total_row}"].number_format = "#,##0.00"
    ws[f"B{total_row + 1}"] = "VAT 20 %"
    ws[f"F{total_row + 1}"] = f"=F{total_row}*0.2"
    ws[f"F{total_row + 1}"].number_format = "#,##0.00"
    ws.column_dimensions["B"].width = 52
    for col in "CDEF":
        ws.column_dimensions[col].width = 16

    ws2 = wb.create_sheet("Design parameters")
    ws2.append(["Parameter", "Value", "Unit", "Note"])
    for name, value, unit in PARAMS:
        ws2.append([name, float(value), unit, "Nominal value"])
    ws2.append(["Peak ground acceleration (seismic category I)", 0.12, "g", "Design basis earthquake"])
    ws2.column_dimensions["A"].width = 44
    ws2.column_dimensions["D"].width = 26
    wb.save(path)


# ── PPTX ─────────────────────────────────────────────────────────────────────
def make_pptx(path: str) -> None:
    from pptx import Presentation
    from pptx.util import Inches, Pt

    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[0])
    s.shapes.title.text = "Unit 3 Construction Progress"
    s.placeholders[1].text = "Monthly report, November 2025 (synthetic data)"

    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "Key milestones"
    body = s.placeholders[1].text_frame
    body.text = "Foundation slab: 1 250 m³ of concrete poured (100 %)"
    for text, level in (
        ("Containment building: dome erection 65 % complete", 0),
        ("Steel liner welds inspected: 412 of 430", 1),
        ("Turbine hall: roof trusses installed, 18 of 24", 0),
        ("Diesel generator building handed over on 14.11.2025", 0),
    ):
        p = body.add_paragraph()
        p.text = text
        p.level = level
    s.notes_slide.notes_text_frame.text = "Mention the delay of 6 days caused by heavy rain."

    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "Radiation monitoring summary"
    rows = [("Room", "Dose rate, µSv/h", "Limit, µSv/h", "Status"),
            ("A-101", "0.12", "2.5", "OK"),
            ("A-214", "1.8", "2.5", "OK"),
            ("B-007", "3.1", "2.5", "Exceeded")]
    shape = s.shapes.add_table(len(rows), 4, Inches(0.6), Inches(1.8), Inches(8.8), Inches(2.2))
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            cell = shape.table.cell(r, c)
            cell.text = text
            cell.text_frame.paragraphs[0].runs[0].font.size = Pt(16)
    prs.save(path)


# ── PDF ──────────────────────────────────────────────────────────────────────
def make_pdf(path: str) -> None:
    import pymupdf

    rows = "".join(f"<tr><td>{n}</td><td>{v}</td><td>{u}</td></tr>" for n, v, u in PARAMS)
    html = f"""
    <h2>Steam Generator SG-1: Technical Data Sheet</h2>
    <p>The steam generator is a horizontal heat exchanger that transfers heat from the
    <b>primary circuit</b> to the <b>secondary circuit</b>. Feedwater flow is controlled within
    ±2 % of the setpoint.</p>
    <table border="1" cellpadding="3">
      <tr><th>Parameter</th><th>Value</th><th>Unit</th></tr>
      {rows}
    </table>
    <p>The heat transfer area is determined by formula (3):</p>
    <p style="text-align:center"><i>Q = k · F · ΔT<sub>ln</sub></i> &nbsp;&nbsp;&nbsp; (3)</p>
    <p>where k = 5.8 kW/(m²·K) is the heat transfer coefficient, F = 6115 m² is the heat
    transfer area and ΔT<sub>ln</sub> = 21.4 K is the logarithmic mean temperature difference.</p>
    <p>Pipe DN 300 PN 16 shall be routed at elevation +12.600 with a slope of 0.003.</p>
    <p style="font-size:9px">Synthetic test document. All values are illustrative.</p>
    """
    story = pymupdf.Story(html=html, user_css="body{font-family:sans-serif;font-size:11px}")
    writer = pymupdf.DocumentWriter(path)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (50, 50, -50, -50)
    more = True
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()


def main() -> None:
    make_docx(os.path.join(HERE, "spec_reactor.docx"))
    make_xlsx(os.path.join(HERE, "bill_of_quantities.xlsx"))
    make_pptx(os.path.join(HERE, "construction_progress.pptx"))
    make_pdf(os.path.join(HERE, "steam_generator_datasheet.pdf"))
    print("Corpus written to", HERE)


if __name__ == "__main__":
    main()
