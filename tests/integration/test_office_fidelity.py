"""XLSX and PPTX through the web UI, the gateway and a real DocuTranslate.

Acceptance tests for the formats of 2.0 Beta 1: formulas, numbers, cell
types, formatting, merged cells and sheets; slides, images, tables,
formatting and presentation structure.  The model is fake (every segment gets
the prefix ``[UK] ``), so the checks are exact.  Skipped without DocuTranslate
(see ``test_shared_queue``).  Synthetic files only.
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from tests.integration.office_checks import (
    check_pptx, check_xlsx, number_issues, pptx_paragraphs, xlsx_texts)
from tests.integration.synthetic_office import rich_pptx, rich_xlsx
from tests.integration.test_shared_queue import (  # noqa: F401  (fixtures)
    DT_BIN, Stream, docutranslate, gateway, ia, leftovers, ollama, session, wait_until)

pytestmark = pytest.mark.skipif(not DT_BIN, reason="DocuTranslate is not installed")
CORPUS = Path(__file__).resolve().parent.parent / "corpus"


def translate(srv, data, name):
    client = session(srv)
    run = Stream(client, doc=data, name=name).join()
    assert not run.of("error"), run.events
    dl = run.of("download")[0]
    assert dl["filename"] == name.replace(".", "_uk.")
    return client.get(dl["url"]).content, [e["text"] for e in run.of("log")]


def test_xlsx(ia, ollama, docutranslate, tmp_path):  # noqa: F811
    src = rich_xlsx()
    out, log = translate(ia, src, "boq.xlsx")
    check_xlsx(src, out)
    a, b = xlsx_texts(src), xlsx_texts(out)
    assert a.keys() == b.keys()
    kept = {"Accepted", "Rejected", "Value", "0012", "1 234", "0.35", "1RL21AA001"}
    # ("Design pressure 12.5 MPa ..." is rich text: every run has the prefix)
    assert {a[k] for k in a if a[k] == b[k]} == kept
    assert all("[UK] " in b[k] for k in a if a[k] not in kept)
    assert number_issues((a[k], b[k]) for k in a) == []
    assert any("формули" in t for t in log)
    assert wait_until(lambda: not leftovers(docutranslate), 5)


def test_xlsx_formulas_give_the_same_results(ia, tmp_path):  # noqa: F811
    """Recalculated by LibreOffice, every formula has the value it had."""
    office = shutil.which("soffice")
    if not office:
        pytest.skip("LibreOffice is not installed")
    from openpyxl import load_workbook
    src = rich_xlsx()
    out, _ = translate(ia, src, "boq.xlsx")
    values = []
    for name, data in (("src", src), ("out", out)):
        (tmp_path / f"{name}.xlsx").write_bytes(data)
        subprocess.run([office, f"-env:UserInstallation=file://{tmp_path}/profile", "--headless",
                        "--convert-to", "xlsx", "--outdir", str(tmp_path / "calc"),
                        str(tmp_path / f"{name}.xlsx")], check=True, timeout=120,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        formulas = load_workbook(tmp_path / f"{name}.xlsx")
        result = load_workbook(tmp_path / "calc" / f"{name}.xlsx", data_only=True)
        values.append({f"{ws.title}!{c.coordinate}": result[ws.title][c.coordinate].value
                       for ws in formulas for row in ws for c in row if c.data_type == "f"})
    assert values[0] == values[1]
    assert values[0]["Pipes!E7"] == 2                      # COUNTIF(..., "Accepted")
    assert values[0]["Summary!D1"] == pytest.approx(60.0123)   # SUM(Limits[Value])


def test_text_read_by_a_formula(ia):  # noqa: F811
    """PR #17 audit: LEFT(A1,1)="A" was TRUE before and FALSE after."""
    from tests.test_xlsx_formulas import workbook
    out, log = translate(ia, workbook({"C1": '=LEFT(A1,1)="A"'}), "status.xlsx")
    texts = xlsx_texts(out)
    assert texts["Data!A1"] == "Accepted"
    assert texts["Data!A2"] == "[UK] Gate valve"
    assert any("формули" in t for t in log)


def test_unresolvable_formula_is_refused_before_the_model(ia, ollama):  # noqa: F811
    from tests.test_xlsx_formulas import workbook
    run = Stream(session(ia), doc=workbook({"C1": '=LEN(INDIRECT("A"&D1))'}),
                 name="a.xlsx").join()
    assert "INDIRECT" in run.of("error")[0]["text"] and not run.of("download")
    assert ollama.doc_prompts == []


def test_pptx(ia, ollama, docutranslate):  # noqa: F811
    src = rich_pptx()
    out, _ = translate(ia, src, "report.pptx")
    check_pptx(src, out)
    a, b = pptx_paragraphs(src), pptx_paragraphs(out)
    assert len(a) == len(b)
    for x, y in zip(a, b):
        assert ("[UK] " in y) if any(c.isalpha() for c in x) else x == y, (x, y)
    assert number_issues(zip(a, b)) == []
    # the engine marks Ukrainian as en-US; the file must not
    with zipfile.ZipFile(io.BytesIO(out)) as z:
        slides = "".join(z.read(n).decode() for n in z.namelist() if n.startswith("ppt/slides/slide"))
    runs = re.findall(r'<a:rPr([^>]*)>(?:(?!</a:r>).)*?<a:t>\[UK\] ', slides, re.S)
    assert runs and all('lang="uk-UA"' in attrs for attrs in runs), runs
    assert wait_until(lambda: not leftovers(docutranslate), 5)


@pytest.mark.parametrize("name,check", [("bill_of_quantities.xlsx", check_xlsx),
                                        ("construction_progress.pptx", check_pptx)])
def test_corpus(ia, name, check):  # noqa: F811
    src = (CORPUS / name).read_bytes()
    out, _ = translate(ia, src, name)
    check(src, out)


def test_workbook_with_only_codes_and_numbers(ia, ollama):  # noqa: F811
    """Nothing to translate: returned as it is, not reported as a failure.

    The engine alone treats an unchanged answer as an error and the whole
    file would be refused."""
    from io import BytesIO

    from openpyxl import Workbook
    wb = Workbook()
    for r in range(1, 30):
        wb.active.append([f"1RL{r:02d}AA001", "1 234", r, f"=C{r}*2"])
    buf = BytesIO()
    wb.save(buf)
    out, _ = translate(ia, buf.getvalue(), "tags.xlsx")
    check_xlsx(buf.getvalue(), out)
    assert xlsx_texts(out) == xlsx_texts(buf.getvalue())
    assert ollama.doc_prompts == []
