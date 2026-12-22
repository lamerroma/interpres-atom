"""Texts that formulas depend on are kept, the others are translated.

Every workbook here is synthetic.  Column A of the first sheet holds texts
A1 "Accepted", A2 "Gate valve", A3 "Pipe", A4 "Pump house"; the checks say
which of them must stay in English after "translation" into "УК ..."."""
import io
import unittest

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, FormulaRule, Rule
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.formula import ArrayFormula
from openpyxl.worksheet.table import Table

from adapters import ooxml_merge, xlsx_formulas
from tests.integration.office_checks import xlsx_texts
from tests.integration.synthetic_office import _share_strings, edit_package
from tests.test_ooxml_merge import translated

TEXTS = ("Accepted", "Gate valve", "Pipe", "Pump house")


def workbook(cells=None, setup=None, texts=TEXTS):
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    for n, text in enumerate(texts, 1):
        ws.cell(n, 1, text)
    wb.create_sheet("Other")
    for ref, value in (cells or {}).items():
        sheet, _, ref = ref.rpartition("!")
        (wb[sheet] if sheet else ws)[ref] = value
    if setup:
        setup(wb, ws)
    buf = io.BytesIO()
    wb.save(buf)
    return _share_strings(buf.getvalue())


def kept(src: bytes, translate=lambda t: "УК " + t) -> set:
    """Numbers of the rows of column A that were not translated."""
    texts = xlsx_texts(translated(src, "xlsx", translate).data)
    before = xlsx_texts(src)
    return {n for n in range(1, 5) if texts[f"Data!A{n}"] == before[f"Data!A{n}"]}


class Base(unittest.TestCase):
    def rows(self, formula, expected, cell="C1", **cells):
        with self.subTest(formula=formula):
            src = workbook({cell: formula, **cells})
            self.assertEqual(kept(src), expected)

    def refused(self, src):
        with self.assertRaises(ooxml_merge.UnsafeFormulas):
            ooxml_merge.prepare(src, "xlsx")


class CellFormulaTests(Base):
    def test_audit_case(self):
        """PR #17 audit: LEFT(A1,1)="A" was TRUE for "Accepted", FALSE after."""
        self.rows('=LEFT(A1,1)="A"', {1})

    def test_functions_that_read_the_text(self):
        for f in ("=LEN(A1)", '=FIND("t",A1)', "=CODE(A1)", "=EXACT(A1,D1)", "=A1<D1",
                  '=SUBSTITUTE(A1,"c","")', "=UNKNOWN_FUNCTION(A1)", "=--A1", "=A1*2",
                  "=IF(LEN(A1)>3,1,0)", '=IF(ISNUMBER(SEARCH("cc",A1)),1,0)', "=A1=D1",
                  '=A1&"x"="Acceptedx"', "=SUM(LEN(A1),2)", "=LEFT($A$1,1)", "=len(a1)",
                  "=MATCH(D1,A1:A1,0)", "=_xlfn.UNIQUE(A1)", '=A1>"M"',
                  "=_xlfn.LET(_xlpm.x,A1,LEFT(_xlpm.x,1))", "=IF(D1=1,LEN(A1),0)",
                  "=LEN(IF(D1=1,A1,\"\"))", "=LEN(INDEX(A1:A1,1))"):
            self.rows(f, {1})

    def test_ranges(self):
        self.rows("=SUMPRODUCT(LEN(A1:A3))", {1, 2, 3})
        self.rows("=SUMPRODUCT(LEN(A:A))", {1, 2, 3, 4})
        self.rows("=SUMPRODUCT(LEN(2:3))", {2, 3})
        self.rows("=COUNTIF(A2:A4,D1)", {2, 3, 4})
        self.rows("=LEN(A2 A2:A3)", {2, 3})
        self.rows("=SUMPRODUCT(LEN((A1,A4)))", {1, 4})
        self.rows("=LEN(A1:INDEX(A:A,2))", {1, 2, 3, 4})
        self.rows("=LEN(OFFSET(A1,1,0))", {1, 2, 3, 4})

    def test_harmless_formulas_do_not_stop_the_translation(self):
        for f in ("=COUNTA(A1:A4)", "=SUM(A1:A4)", "=ROWS(A1:A4)", '=IF(A1="","",1)',
                  '=IF(A1<>"",D1*2,0)', "=ISBLANK(A1)", "=ISTEXT(A1)", "=A1",
                  '=A1&" / "&A2', '=CONCATENATE(A1," ",A2)', '=IF(D1>5,A1,A2)',
                  "=IFERROR(A1,\"\")", "=A1=5", "=SUMIF(B1:B4,\">5\",A1:A4)", "=MAX(A:A)",
                  "=INDEX(A1:A4,2)", '=COUNTIF(A1:A4,">5")', '=COUNTIF(A1:A4,"?*")',
                  "=HYPERLINK(\"#Other!A1\",A1)", "=SUM(INDIRECT(\"D\"&D1))", '="A1"',
                  "='[1]Sheet 1'!A1=LEN([1]Data!A1)", "=LEN(#REF!)", "=LEN(Data!#REF!)"):
            self.rows(f, set())

    def test_comparison_with_a_literal_keeps_only_matching_texts(self):
        self.rows('=IF(A1="accepted",1,0)', {1})
        self.rows('=IF(A2="accepted",1,0)', {1})            # the text is kept everywhere
        self.rows('=COUNTIF(A1:A4,"P*")', {3, 4})
        self.rows('=COUNTIF(A1:A4,"????")', {3})
        self.rows('=SUM(COUNTIF(A1:A4,{"Accepted","Pipe"}))', {1, 3})
        self.rows('=SUMIFS(D1:D4,A1:A4,"Pipe",B1:B4,">1")', {3})
        self.rows('=MATCH("Pipe",A1:A4,0)', {3})
        self.rows('=MATCH("Pipe",A1:A4,1)', {1, 2, 3, 4})
        self.rows('=COUNTIF(A1:A4,">Pipe")', {1, 2, 3, 4})

    def test_translation_must_not_start_to_match_a_literal(self):
        src = workbook({"C1": '=IF(A2="УК Gate valve",1,0)'})
        self.assertEqual(kept(src), {2})
        src = workbook({"C1": '=COUNTIF(A1:A4,"УК*")'})
        self.assertEqual(kept(src), {1, 2, 3, 4})

    def test_through_other_cells(self):
        self.rows('=LEFT(B1,1)="A"', {1}, B1="=A1")
        self.rows('=LEFT(B1,1)="A"', {1, 2}, B1='=A1&A2')
        self.rows("=LEN(B1)", {3}, B1="=B2", B2="=B3", B3="=A3")
        self.rows('=B1="Accepted"', {1}, B1="=A1")
        self.rows('=B1="Accepted x"', {1}, B1='=A1&" x"')
        self.rows("=SUMPRODUCT(LEN(B1:B9))", {4}, B5='=IF(D1=1,A4,"")')
        self.rows("=COUNTA(B1:B9)", set(), B5="=A4")

    def test_lookup_keeps_the_key_column_only(self):
        cells = {"Other!A1": "=VLOOKUP(Data!D1,Data!A1:B4,2,FALSE)", "B1": "Shown text"}
        src = workbook(cells)
        self.assertEqual(kept(src), {1, 2, 3, 4})
        self.assertEqual(xlsx_texts(translated(src, "xlsx").data)["Data!B1"], "УК Shown text")
        cells["Other!B1"] = "=LEN(A1)"                      # and now it is read
        self.assertEqual(xlsx_texts(translated(workbook(cells), "xlsx").data)["Data!B1"],
                         "Shown text")

    def test_other_sheets_and_names(self):
        self.rows("=LEN(Data!A2)", {2}, cell="Other!A1")
        self.rows("=LEN('Data'!A2)", {2}, cell="Other!A1")
        self.rows("=SUMPRODUCT(LEN(Data:Other!A2))", {2}, cell="Other!C1")

        def names(formula, value, **kw):
            def setup(wb, ws):
                wb.defined_names["Status"] = DefinedName("Status", attr_text=value)
                ws["C1"] = formula
            return kept(workbook(setup=setup))
        self.assertEqual(names("=LEN(Status)", "Data!$A$3"), {3})
        self.assertEqual(names("=LEN(status)", "Data!$A$2:$A$3"), {2, 3})
        self.assertEqual(names("=Status", "LEN(Data!$A$3)"), {3})
        self.assertEqual(names("=Status", "Data!$A$3"), set())
        self.assertEqual(names("=LEN(Status)", "Data!A1"), {1, 2, 3, 4})   # moves
        self.assertEqual(names("=A3=Status", '"Pipe"'), {3})

    def test_equal_texts_stay_equal(self):
        src = workbook({"B7": "Pipe", "C1": "=LEN(A3)"})
        self.assertEqual(xlsx_texts(translated(src, "xlsx").data)["Data!B7"], "Pipe")

    def test_array_shared_and_table_formulas(self):
        def array(wb, ws):
            ws["C1"] = ArrayFormula("C1:C2", "=LEN(A1:A2)")
        self.assertEqual(kept(workbook(setup=array)), {1, 2})

        def spill(wb, ws):
            ws["C1"] = ArrayFormula("C1:C2", "=A1:A2")
            ws["D1"] = "=LEN(C2)"
        self.assertEqual(kept(workbook(setup=spill)), {1, 2})

        src = workbook({"C1": "=LEN(A1)", "C2": "=LEN(A2)", "C3": "=LEN(A3)"})
        shared = edit_package(src, lambda n, t: t.replace(
            "<f>LEN(A1)</f>", '<f t="shared" ref="C1:C3" si="0">LEN(A1)</f>').replace(
            "<f>LEN(A2)</f>", '<f t="shared" si="0"/>').replace(
            "<f>LEN(A3)</f>", '<f t="shared" si="0"/>'))
        self.assertIn(b'si="0"/>', _part(shared, "xl/worksheets/sheet1.xml"))
        self.assertEqual(kept(shared), {1, 2, 3})
        self.refused(edit_package(shared, lambda n, t: t.replace(">LEN(A1)<", "><")))

    def test_table_references(self):
        def table(formula, cell="F1"):
            def setup(wb, ws):
                for r in range(4, 0, -1):
                    ws.cell(r + 1, 1, ws.cell(r, 1).value)
                ws["A1"], ws["B1"] = "Name", "Note"
                for r in range(2, 6):
                    ws.cell(r, 2, f"Remark {chr(63 + r)}")
                ws.add_table(Table(displayName="Items", ref="A1:B5"))
                ws[cell] = formula
            texts = xlsx_texts(translated(workbook(setup=setup), "xlsx").data)
            return [{v for k, v in texts.items() if k in {f"Data!{c}{r}" for r in range(2, 6)}
                     and not v.startswith("УК")} for c in "AB"]
        remarks = {"Remark A", "Remark B", "Remark C", "Remark D"}
        self.assertEqual(table("=SUMPRODUCT(LEN(Items[Name]))"), [set(TEXTS), set()])
        self.assertEqual(table("=LEN(Items[[#This Row],[Note]])", "C2"), [set(), remarks])
        self.assertEqual(table("=SUMPRODUCT(LEN(Items[[Name]:[Note]]))"), [set(TEXTS), remarks])
        self.assertEqual(table("=SUMPRODUCT(LEN(Items))"), [set(TEXTS), remarks])
        self.assertEqual(table("=COUNTA(Items[Name])"), [set(), set()])

    def test_computed_addresses_are_refused(self):
        self.refused(workbook({"C1": '=LEN(INDIRECT("A"&D1))'}))
        self.refused(workbook({"C1": "=LEN(B1)", "B1": '=INDIRECT("A"&D1)'}))
        self.refused(workbook({"C1": '=INDIRECT("A"&D1)=D2'}))
        self.refused(workbook({"C1": "=LEN(A1"}))                       # unreadable
        self.assertEqual(kept(workbook({"C1": '=INDIRECT(A1)'})), {1})  # only shown


class RuleTests(Base):
    def rule(self, area, rule, expected):
        with self.subTest(rule=rule.type, formula=rule.formula):
            src = workbook(setup=lambda wb, ws: ws.conditional_formatting.add(area, rule))
            self.assertEqual(kept(src), expected)

    def test_conditional_formatting(self):
        self.rule("A1:A3", FormulaRule(formula=['LEFT(A1,1)="A"']), {1, 2, 3})
        self.rule("C1:C3", FormulaRule(formula=["LEN($A2)>4"]), {2, 3, 4})
        self.rule("A1:A4", CellIsRule(operator="equal", formula=['"Pipe"']), {3})
        self.rule("A1:A4", CellIsRule(operator="greaterThan", formula=["10"]), set())
        self.rule("A1:A3", CellIsRule(operator="equal", formula=["$D$1"]), {1, 2, 3})
        self.rule("A1:A2", Rule(type="duplicateValues"), {1, 2})
        self.rule("A1:A4", Rule(type="containsText", operator="containsText", text="valve",
                                formula=['NOT(ISERROR(SEARCH("valve",A1)))']), {2})
        self.rule("A1:A4", Rule(type="beginsWith", operator="beginsWith", text="P",
                                formula=['LEFT(A1,1)="P"']), {3, 4})

    def test_rules_in_extensions(self):
        ext = ('<extLst><ext uri="{{78C0D931-6437-407d-A8EE-F0AAD7539E65}}" xmlns:x14="http://'
               'schemas.microsoft.com/office/spreadsheetml/2009/9/main"><x14:conditional'
               'Formattings><x14:conditionalFormatting xmlns:xm="http://schemas.microsoft.com/'
               'office/excel/2006/main"><x14:cfRule type="expression" priority="1"><xm:f>{}'
               '</xm:f></x14:cfRule><xm:sqref>C1:C2</xm:sqref></x14:conditionalFormatting>'
               '</x14:conditionalFormattings></ext></extLst></worksheet>').format("LEN(A1)&gt;4")
        src = edit_package(workbook(), lambda n, t: t.replace("</worksheet>", ext)
                           if n.endswith("sheet1.xml") else t)
        self.assertEqual(kept(src), {1, 2})

    def test_data_validation(self):
        def rule(**kw):
            def setup(wb, ws):
                dv = DataValidation(**kw)
                dv.add("C1:C4")
                ws.add_data_validation(dv)
            return kept(workbook(setup=setup))
        self.assertEqual(rule(type="list", formula1="$A$1:$A$2"), {1, 2})
        self.assertEqual(rule(type="list", formula1='"Pipe,Accepted"'), {1, 3})
        self.assertEqual(rule(type="custom", formula1="LEN(A1)>4"), {1, 2, 3, 4})
        self.assertEqual(rule(type="list", formula1="INDIRECT($A$2)"), {2})


class RegionTests(unittest.TestCase):
    def test_intervals(self):
        r = xlsx_formulas.Region()
        self.assertEqual(r.add(5, 1, 7, 1), [(5, 7)])
        self.assertEqual(r.add(6, 1, 9, 1), [(8, 9)])
        self.assertEqual(r.add(1, 1, 2, 1), [(1, 2)])
        self.assertEqual(r.add(1, 1, 20, 1), [(3, 4), (10, 20)])
        self.assertEqual(r.add(2, 1, 20, 1), [])
        self.assertIn((20, 1), r)
        self.assertNotIn((21, 1), r)
        self.assertNotIn((20, 2), r)


def _part(data, name):
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return zf.read(name)


if __name__ == "__main__":
    unittest.main()
