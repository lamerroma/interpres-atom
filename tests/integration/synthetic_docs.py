"""Synthetic technical DOCX files for integration tests (no real documents)."""

import io

from docx import Document
from docx.shared import Pt

NUMBERS = ["1 234", "15,7", "0.35", "DN 300", "C30/37", "A500C", "REI 120",
           "2026-12-17", "12.5 MPa"]


def short_docx() -> bytes:
    doc = Document()
    doc.add_heading("Reactor coolant pump: technical requirements", level=1)
    p = doc.add_paragraph("The design pressure of the primary circuit is ")
    p.add_run("15,7 MPa").bold = True
    p.add_run(" and the nominal flow rate is 1 234 m3/h.")
    doc.add_paragraph("Concrete class C30/37, reinforcement A500C, fire resistance REI 120.")
    table = doc.add_table(rows=3, cols=3)
    for r, row in enumerate([("Parameter", "Value", "Unit"),
                             ("Pipe diameter", "DN 300", "mm"),
                             ("Wall thickness", "12.5", "mm")]):
        for c, text in enumerate(row):
            table.cell(r, c).text = text
    doc.add_paragraph("Revision date: 2026-12-17. Leak rate limit 0.35 l/h at 12.5 MPa.")
    return _save(doc)


def long_docx(paragraphs: int = 80) -> bytes:
    doc = Document()
    doc.add_heading("Steam generator inspection programme", level=1)
    for i in range(1, paragraphs + 1):
        if i % 20 == 1:
            doc.add_heading(f"Section {i // 20 + 1}. Inspection scope", level=2)
        run = doc.add_paragraph().add_run(
            f"Item {i}: inspect weld joint W-{i:03d} of the feedwater nozzle; "
            f"acceptance limit {i * 0.25:.2f} mm, test pressure 12.5 MPa, "
            f"duration {i % 7 + 1} h. Record results in form QA-{1000 + i}.")
        run.font.size = Pt(11)
        if i % 25 == 0:
            t = doc.add_table(rows=2, cols=2)
            t.cell(0, 0).text, t.cell(0, 1).text = "Weld", "Limit, mm"
            t.cell(1, 0).text, t.cell(1, 1).text = f"W-{i:03d}", f"{i * 0.25:.2f}"
    return _save(doc)


def structure(data: bytes) -> dict:
    doc = Document(io.BytesIO(data))
    text = "\n".join(p.text for p in doc.paragraphs)
    for t in doc.tables:
        for row in t.rows:
            text += "\n" + " | ".join(c.text for c in row.cells)
    return {"paragraphs": len(doc.paragraphs), "tables": len(doc.tables),
            "cells": [len(t.rows) * len(t.columns) for t in doc.tables], "text": text}


def _save(doc) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
