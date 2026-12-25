"""Put translated texts back into the *source* package.

This module does XLSX and PPTX and has the common parts; DOCX is in
``adapters/docx_merge.py``.

DocuTranslate rewrites whole XML parts.  Checked on 1.7.11 with synthetic
files, that loses things a technical document must keep:

* XLSX: ``mc:Ignorable`` keeps prefixes whose namespace declarations are gone
  (Excel then reports a damaged file); table columns are renamed while
  formulas still say ``Table[Old name]``; texts that formulas compare with
  (``IF(E4="Accepted",...)``, list validation) are translated, so results
  change;
* PPTX: neighbouring runs that differ only in bold, italic or underline are
  merged into the first one, and text auto-fit is switched on.

So the engine's file is used only as a list of translated texts.  They are
written into the text nodes of the source package; every other byte
(formulas, numbers, styles, merged cells, relations, media) is copied from
the source.

Every text node of the copy that goes to the engine carries an id, and the
translation is taken from the node with the same id.  For XLSX the address of
every text cell must also lead to the same id in both files.  A lost,
repeated or moved id, or a text where an empty one was sent, means that the
translation cannot be attributed with certainty: :class:`Mismatch` is raised
and no document is given out.

Texts that formulas depend on (``adapters/xlsx_formulas.py``) stay as in the
source.  If that cannot be decided, :class:`UnsafeFormulas` is raised before
any model call.

All work is done in RAM.  Nothing is logged here.
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import zip_longest
from typing import Callable, Iterable, Iterator, Optional

from lxml import etree

from adapters import integrity, xlsx_formulas
from postprocess import restore_numbers
from text_adapter import checks, quantities

FORMATS = ("docx", "xlsx", "pptx")

_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_WORKSHEET = re.compile(r"xl/worksheets/[^/]+\.xml")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
# id of a text node; exists only in the copy that is sent to the engine
_ID = "iaid"
_LETTER = re.compile(r"[^\W\d_]")
# one word of capitals and digits: a tag, grade or part number
_CODE = re.compile(r"(?=[^\d]*\d)[A-Z0-9][A-Z0-9./\-_:+]*")


# the number check takes long on more text; no Excel cell is longer
MAX_COMPARED = 32_767


class Mismatch(Exception):
    """The two packages do not have the same text structure."""


class UnsafeFormulas(Mismatch):
    """It cannot be told which texts the formulas of the workbook read."""


@dataclass
class Merged:
    data: bytes = field(repr=False)
    segments: int = 0             # texts with words
    changed: int = 0              # of them, different from the source
    kept_for_formulas: int = 0    # left as in the source: formulas use them
    lost: int = 0                 # empty in the engine's file, source kept
    unchecked: int = 0            # too long for the number check
    issues: list = field(default_factory=list, repr=False)   # checks.Issues
    # (source text, what is wrong): the translation was refused, source kept
    damaged: list = field(default_factory=list, repr=False)
    doubtful: list = field(default_factory=list, repr=False)  # source texts

    @property
    def status(self) -> str:
        """"complete" only if no loss, change or doubt was found."""
        if self.damaged or self.lost:
            return integrity.PARTIAL
        if self.issues or self.doubtful or self.unchecked or self.segments and not self.changed:
            return integrity.CHECK
        return integrity.COMPLETE

    @property
    def warnings(self) -> tuple:
        """Messages for the document's owner; they may quote its numbers."""
        from text_adapter.engine import number_warnings
        out = []
        if self.damaged:
            shown = [f"{integrity.quote(text)} ({what})" for text, what in self.damaged[:10]]
            more = len(self.damaged) - len(shown)
            out.append("Модель змінила або втратила числа чи позначення. Там залишено текст "
                       f"ОРИГІНАЛУ, фрагментів: {len(self.damaged)}: " + "; ".join(shown)
                       + (f" та ще {more}" if more else "") + ".")
        if self.kept_for_formulas:
            out.append("Залишено як в оригіналі, бо на ці тексти посилаються формули "
                       f"або списки: {self.kept_for_formulas}.")
        if self.lost:
            out.append(f"Не перекладено (залишено оригінал), фрагментів: {self.lost}.")
        if self.doubtful:
            shown = "; ".join(map(integrity.quote, self.doubtful[:10]))
            more = len(self.doubtful) - 10
            out.append("Можлива втрата змісту: переклад надто короткий або такий самий, як в іншого "
                       f"тексту. Звірте з оригіналом: {shown}" + (f" та ще {more}" if more > 0 else "")
                       + ".")
        if self.segments and not self.changed and not self.damaged:
            out.append("Жоден текст документа не змінився: перевірте мову перекладу.")
        if self.unchecked:
            out.append("Числа не перевірено, бо абзац надто довгий, абзаців: "
                       f"{self.unchecked}.")
        return tuple(out + number_warnings(self.issues))


# ── package helpers ─────────────────────────────────────────────────────────
def _parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                           huge_tree=False, remove_blank_text=False)


def _parse(zf: zipfile.ZipFile, name: str):
    try:
        root = etree.fromstring(zf.read(name), _parser())
    except (KeyError, etree.XMLSyntaxError, zipfile.BadZipFile, ValueError) as e:
        raise Mismatch(type(e).__name__) from None
    if root.getroottree().docinfo.doctype:
        raise Mismatch("DOCTYPE")          # never present in Office files
    return root


def _dump(root) -> bytes:
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)


def _open(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError, OSError):
        raise Mismatch("not a package") from None


def _rewrite(zf: zipfile.ZipFile, parts: dict) -> bytes:
    """Copy the package; only ``parts`` get new content."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in zf.infolist():
            new = parts.get(item.filename)
            dst.writestr(item, zf.read(item) if new is None else new)
    return out.getvalue()


def _rels(zf: zipfile.ZipFile, part: str) -> dict:
    """{relationship id: (type suffix, target part)} of ``part``."""
    folder, name = posixpath.split(part)
    rels = f"{folder}/_rels/{name}.rels"
    if rels not in zf.namelist():
        return {}
    out = {}
    for rel in _parse(zf, rels):
        if not isinstance(rel.tag, str) or rel.get("TargetMode") == "External":
            continue
        target = rel.get("Target", "")
        path = target.lstrip("/") if target.startswith("/") else \
            posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id")] = (rel.get("Type", "").rsplit("/", 1)[-1], path)
    return out


# ── ids ─────────────────────────────────────────────────────────────────────
def _mark(groups: list[list], prefix: str) -> None:
    """Give every text node of a cell or paragraph its id."""
    for g, nodes in enumerate(groups):
        for t, node in enumerate(nodes):
            node.set(_ID, f"{prefix}.{g}.{t}")


def _match(source: list[list], result: list[list], prefix: str) -> tuple[list, list[int]]:
    """Nodes of ``result`` in the order of ``source``, and for each group of
    ``result`` the number of its source group (-1: a group without text).

    Whatever the order of the XML is, each group must come back whole and
    exactly once."""
    found: list = [None] * len(source)
    where = []
    for nodes in result:
        if not nodes:
            where.append(-1)
            continue
        m = re.fullmatch(rf"{re.escape(prefix)}\.(\d{{1,9}})\.0", nodes[0].get(_ID) or "")
        g = int(m[1]) if m else len(source)
        if g >= len(source) or found[g] is not None or len(nodes) != len(source[g]) or any(
                n.get(_ID) != f"{prefix}.{g}.{t}" for t, n in enumerate(nodes)):
            raise Mismatch("text ids")
        found[g] = nodes
        where.append(g)
    for g, nodes in enumerate(source):
        if found[g] is None:
            if nodes:
                raise Mismatch("text ids")
            found[g] = []
    return found, where


def _must_be_blank(nodes: list) -> None:
    """The engine got no text here, so it must not return one."""
    if any((n.text or "").strip() for n in nodes):
        raise Mismatch("unexpected text")


def _digest(source: bytes) -> str:
    """Ties the ids to one document."""
    return hashlib.sha256(source).hexdigest()[:10]


# ── texts ───────────────────────────────────────────────────────────────────
def _fixed(text: str) -> bool:
    """Texts that are never translated: no words, or a single code."""
    return not _LETTER.search(text) or bool(_CODE.fullmatch(text.strip()))


def _set_cell_text(node, text: str) -> None:
    text = _CONTROL.sub("", text)
    if node.text != text:
        node.text = text
        if text != text.strip() or "\n" in text:
            node.set(_XML_SPACE, "preserve")


def _merge_texts(src: list[str], out: list[str],
                 joined: Optional[list[bool]] = None,
                 langs: tuple = ("", "")) -> tuple[list[str], int]:
    """New texts of one paragraph or cell and how many segments were lost.

    ``src`` and ``out`` are the texts of its runs; ``joined[i]`` means that
    the engine translates run i together with the previous one, puts the
    translation into the first of them and empties the rest.  Models drop the
    spaces around a segment, so they are taken from the source, and numbers
    get the spelling of the source."""
    whole = "".join(src)
    joined = joined or [False] * len(src)
    new, lost, i = list(src), 0, 0
    while i < len(src):
        end = i + 1
        while end < len(src) and joined[end] and not out[end]:
            end += 1
        segment = "".join(src[i:end])
        if segment.strip():
            if not out[i].strip():
                lost += 1                       # keep the source text
            elif out[i] != segment:
                lead = segment[:len(segment) - len(segment.lstrip())]
                tail = segment[len(segment.rstrip()):]
                text = restore_numbers(whole, out[i].strip())
                new[i] = lead + quantities.restore_spelling(whole, text, *langs) + tail
                new[i + 1:end] = [""] * (end - i - 1)
        i = end
    return new, lost


class _Report:
    def __init__(self, lang_from: str, lang_to: str):
        self.langs = (lang_from, lang_to)
        self.m = Merged(b"")
        self._seen: dict[str, str] = {}               # translation -> its source

    def refuse(self, src: str, new: str) -> bool:
        """True if the translation is damaged: the source text must stay."""
        if _fixed(src) or len(src) > MAX_COMPARED:
            return False
        what = integrity.damage(src, new, self.langs)
        if what:
            self.m.segments += 1
            self.m.damaged.append((src, what))
        return bool(what)

    def _doubt(self, src: str, new: str) -> bool:
        first = self._seen.setdefault(_norm(new), src)
        return integrity.much_shorter(src, new) or len(src) >= 40 and _norm(first) != _norm(src) \
            and SequenceMatcher(None, _norm(first)[:500], _norm(src)[:500], autojunk=False).ratio() < 0.6

    def text(self, src: str, new: str, lost: int = 0) -> None:
        if _fixed(src):
            return
        if not lost and integrity.untranslated(src, new, self.langs[1]):
            lost = 1
        if src != new and self._doubt(src, new):
            self.m.doubtful.append(src)
        self.m.segments += 1
        self.m.changed += src != new
        self.m.lost += lost
        if len(src) > MAX_COMPARED:
            self.m.unchecked += 1
            return
        issue = checks.compare(src, new, *self.langs)
        unit = quantities.changed_unit_name(src, new)     # "mm" alone in a cell
        if unit:
            issue.units.append(unit)
        if issue:
            self.m.issues.append(issue)


# ── XLSX ────────────────────────────────────────────────────────────────────
def _string_groups(root) -> list[list]:
    """Text nodes of every shared or inline string, without phonetic hints."""
    if root.tag == f"{{{_S}}}sst":
        holders = root.iterchildren(f"{{{_S}}}si")
    else:
        holders = (i for c in root.iter(f"{{{_S}}}c") if c.get("t") == "inlineStr"
                   for i in c.iterchildren(f"{{{_S}}}is"))
    return [[t for t in h.iter(f"{{{_S}}}t") if t.getparent().tag != f"{{{_S}}}rPh"]
            for h in holders]


def _paragraphs(root) -> list[list]:
    """DrawingML text nodes per paragraph."""
    return [list(p.iter(f"{{{_A}}}t")) for p in root.iter(f"{{{_A}}}p")]


def _texts(nodes: Iterable) -> list[str]:
    return [n.text or "" for n in nodes]


_LITERAL = re.compile(r'"((?:[^"]|"")*)"')
_COLUMN = re.compile(r"\[[@#]?((?:[^\[\]']|'.)+)\]")


def _norm(text: str) -> str:
    """Excel compares texts without case; line breaks are encoded in names."""
    return re.sub(r"\s+", " ", text.replace("_x000a_", " ").replace("_x000A_", " ")
                  ).strip().casefold()


class _UsedByFormulas:
    """Texts of the workbook that formulas, lists and filters refer to."""

    def __init__(self) -> None:
        self.exact: set[str] = set()
        self.patterns: set[str] = set()

    def formula(self, text: str, is_list: bool = False) -> None:
        for lit in _LITERAL.findall(text or ""):
            self.literal(lit.replace('""', '"'))
            if is_list:
                for part in lit.split(","):
                    self.literal(part)
        # outside of string literals: Table[Column], [@Column]
        for name in _COLUMN.findall(_LITERAL.sub("", text or "")):
            self.exact.add(_norm(re.sub(r"'(.)", r"\1", name)))

    def literal(self, value: str) -> None:
        value = re.sub(r"^(?:<>|<=|>=|=|<|>)", "", value)      # COUNTIF criteria
        wild = re.search(r"(?<!~)[*?]", value)
        if not _LETTER.search(value) and not (wild and value.strip("*") not in ("", "?")):
            return                          # "?*" is any text, before and after
        self.exact.add(_norm(value))
        if wild:
            self.patterns.add(_norm(value))
            if len(self.patterns) > _MAX_PATTERNS:
                raise Mismatch("too many wildcard criteria")
        else:
            self.exact.add(_norm(value.replace("~", "")))

    def __contains__(self, text: str) -> bool:
        key = _norm(text)
        return key in self.exact or any(_wildcard(p, key) for p in self.patterns)


_MAX_PATTERNS = 1000


def _wildcard(pattern: str, text: str) -> bool:
    """Excel wildcards ``*``, ``?``, ``~*`` in O(len * len), no backtracking."""
    tokens = re.findall(r"~[*?~]|.", pattern, re.DOTALL)
    p = t = 0
    star, mark = -1, 0
    while t < len(text):
        tok = tokens[p] if p < len(tokens) else None
        if tok == "*":
            star, mark = p, t
            p += 1
        elif tok == "?" or (tok is not None and tok[-1] == text[t]):
            p, t = p + 1, t + 1
        elif star >= 0:
            mark += 1
            p, t = star + 1, mark
        else:
            return False
    return all(tok == "*" for tok in tokens[p:])


# ── workbook scan ───────────────────────────────────────────────────────────
def _stream(zf: zipfile.ZipFile, name: str, tags: tuple, events: tuple = ("end",)) -> Iterator:
    try:
        with zf.open(name) as fh:
            yield from etree.iterparse(fh, events=events, tag=tags, resolve_entities=False,
                                       no_network=True, load_dtd=False, huge_tree=False)
    except (etree.XMLSyntaxError, zipfile.BadZipFile, KeyError) as e:
        raise Mismatch(type(e).__name__) from None


def _cells(zf: zipfile.ZipFile, name: str, others: tuple = ()) -> Iterator[tuple]:
    """(row, column, element) of every cell; (0, 0, element) for ``others``.

    Addresses may be omitted in the file.  They must grow, as Excel requires:
    with a repeated address nobody can tell which cell is meant."""
    row = col = 0
    row_tag, cell_tag = f"{{{_S}}}row", f"{{{_S}}}c"
    for event, el in _stream(zf, name, (row_tag, cell_tag, *others), ("start", "end")):
        if el.tag == row_tag:
            if event == "start":
                number = el.get("r")
                new = int(number) if number and number.isdigit() else row + 1
                if new <= row:
                    raise Mismatch("cell order")
                row, col = new, 0
            else:
                el.clear()
                while el.getprevious() is not None:
                    del el.getparent()[0]
        elif event == "end":
            if el.tag != cell_tag:
                yield 0, 0, el
                continue
            ref = el.get("r")
            if ref:
                r, new = _position(ref)
            else:
                r, new = row, col + 1
            if r != row or new <= col:
                raise Mismatch("cell order")
            col = new
            yield row, col, el


def _position(ref: str) -> tuple[int, int]:
    try:
        return xlsx_formulas.cell_position(ref)
    except xlsx_formulas.Unresolvable:
        raise Mismatch("cell address") from None


def _shared_index(cell) -> int:
    value = cell.findtext(f"{{{_S}}}v") or ""
    if not value.strip().isdigit():
        raise Mismatch("string index")
    return int(value)


def _text_cells(zf: zipfile.ZipFile, name: str, shared: list, inline: list) -> Iterator[tuple]:
    """(row, column, string) of every cell with a text; ``shared`` and
    ``inline`` tell what each shared string and each inline string is."""
    n = 0
    for row, col, el in _cells(zf, name):
        kind = el.get("t")
        if kind == "s":
            i = _shared_index(el)
            if i >= len(shared):
                raise Mismatch("string index")
            yield row, col, shared[i]
        elif kind == "inlineStr" and el.find(f"{{{_S}}}is") is not None:
            if n >= len(inline):
                raise Mismatch("inline strings")
            yield row, col, inline[n]
            n += 1


@dataclass
class _Scan:
    used: _UsedByFormulas
    tables: list                   # table parts
    strings: list                  # parts with cell strings
    sheets: dict                   # worksheet part -> sheet name


def _sheet_names(zf: zipfile.ZipFile, workbook) -> list[tuple[str, str]]:
    """(name, part) in tab order; sheets nobody lists get their part name."""
    rels = _rels(zf, "xl/workbook.xml")
    out = [(el.get("name", ""), rels.get(el.get(f"{{{_R}}}id"), ("", ""))[1])
           for el in workbook.iter(f"{{{_S}}}sheet")]
    known = {part for _, part in out}
    return out + [(n, n) for n in zf.namelist()
                  if _WORKSHEET.fullmatch(n) and n not in known]


def _scan_workbook(zf: zipfile.ZipFile) -> _Scan:
    """Find the texts that formulas, lists, rules and filters depend on."""
    try:
        return _scan(zf)
    except xlsx_formulas.Unresolvable as e:
        raise UnsafeFormulas(str(e)) from None


def _scan(zf: zipfile.ZipFile) -> _Scan:
    names, used = zf.namelist(), _UsedByFormulas()
    workbook = _parse(zf, "xl/workbook.xml")
    sheets = _sheet_names(zf, workbook)
    book = xlsx_formulas.Workbook([n for n, _ in sheets], _norm)
    for el in workbook.iter(f"{{{_S}}}definedName"):
        text, scope = "".join(el.itertext()), el.get("localSheetId")
        used.formula(text)
        if scope is None or scope.isdigit() and int(scope) < len(sheets):
            sheet = sheets[int(scope)][0].casefold() if scope else ""
            book.names[sheet, el.get("name", "").casefold()] = text

    tables = [n for n in names if n.startswith("xl/tables/") and n.endswith(".xml")]
    worksheets = {part: name for name, part in sheets if _WORKSHEET.fullmatch(part)
                  and part in names}
    owner = {p: sheet for part, sheet in worksheets.items()
             for kind, p in _rels(zf, part).values() if kind == "table"}
    for n in tables:
        root = _parse(zf, n)
        for el in root.iter(f"{{{_S}}}calculatedColumnFormula", f"{{{_S}}}totalsRowFormula"):
            used.formula("".join(el.itertext()))
        if n in owner:
            table = xlsx_formulas.Table(
                owner[n].casefold(), xlsx_formulas.parse_box(root.get("ref", "")),
                tuple(_norm(c.get("name") or "") for c in root.iter(f"{{{_S}}}tableColumn")))
            for name in (root.get("name"), root.get("displayName")):
                if name:
                    book.tables[name.casefold()] = table
        _scan_filters(root, used)

    tracker = xlsx_formulas.Tracker(book)
    strings = [n for n in names if n == "xl/sharedStrings.xml"]
    strings += [part for part, sheet in worksheets.items()
                if _scan_sheet(zf, part, sheet, used, tracker)]
    for n in names:
        if re.fullmatch(r"xl/pivotCache/pivotCacheDefinition\d*\.xml", n):
            for el in _parse(zf, n).iter(f"{{{_S}}}worksheetSource"):
                _pivot_source(el, book, tracker)
    _keep_protected(zf, tracker.finish(), worksheets, strings, used)
    return _Scan(used, tables, strings, worksheets)


def _pivot_source(el, book, tracker) -> None:
    """A refreshed pivot table finds its items and filters by their text."""
    target = el.get("name") or el.get("ref") or ""
    sheet = el.get("sheet") or ""
    if el.get(f"{{{_R}}}id") or not target:
        return                                              # another workbook
    prefix = "'" + sheet.replace("'", "''") + "'!" if sheet else ""
    for _, ref in book.dependencies(prefix + target, sheet):
        tracker.protect(ref.sheet, (ref.r1, ref.c1, ref.r2, ref.c2))


def _scan_filters(root, used: _UsedByFormulas) -> None:
    for el in root.iter("{*}filter", "{*}customFilter"):
        if el.get("val"):
            used.literal(el.get("val"))


_RULES = tuple("{*}" + t for t in ("conditionalFormatting", "dataValidation", "autoFilter"))


def _scan_sheet(zf: zipfile.ZipFile, part: str, sheet: str, used: _UsedByFormulas,
                tracker: "xlsx_formulas.Tracker") -> bool:
    """Collect what the formulas of a sheet use; True if it has inline strings."""
    inline = False
    masters: dict[str, list] = {}                # shared formulas: (cell, text)
    followers: dict[str, list] = {}
    f_tag = f"{{{_S}}}f"
    for row, col, el in _cells(zf, part, _RULES):
        if not row:
            kind = etree.QName(el).localname
            if kind == "autoFilter":
                _scan_filters(el, used)
            elif kind == "dataValidation":
                _scan_validation(el, sheet, used, tracker)
            else:
                _scan_conditions(el, sheet, used, tracker)
            continue
        inline = inline or el.get("t") == "inlineStr"
        f = el.find(f_tag)
        if f is None:
            continue
        text, kind, box = f.text or "", f.get("t"), f.get("ref")
        used.formula(text)
        if kind == "shared":
            key = f.get("si") or ""
            followers.setdefault(key, []).append((row, col))
            if text:
                masters.setdefault(key, []).append(((row, col), text))
        elif kind == "dataTable":
            for attr in ("r1", "r2"):
                if f.get(attr):
                    tracker.protect(sheet, xlsx_formulas.parse_box(f.get(attr)))
        elif text and kind == "array" and box:
            tracker.array(sheet, xlsx_formulas.parse_box(box), text)
        elif text:
            tracker.cell(sheet, row, col, text)
    for key, cells in followers.items():
        if key not in masters:
            raise xlsx_formulas.Unresolvable("shared formula without a text")
        for origin, text in masters[key]:
            tracker.fill(sheet, origin, cells, text)
    return inline


def _areas(el) -> list[tuple]:
    text = el.get("sqref") or " ".join("".join(c.itertext()) for c in el
                                       if isinstance(c.tag, str)
                                       and etree.QName(c).localname == "sqref")
    return [xlsx_formulas.parse_box(x) for x in text.split()]


def _formulas(el) -> list[str]:
    """Formula texts inside a rule; in extensions they are one level deeper."""
    return ["".join(x.itertext()) for x in el.iter("{*}formula", "{*}formula1", "{*}formula2",
                                                   "{http://schemas.microsoft.com/office/excel"
                                                   "/2006/main}f")
            if not (etree.QName(x).localname != "f" and len(x))]


def _scan_validation(el, sheet: str, used: _UsedByFormulas, tracker) -> None:
    boxes = _areas(el)
    for text in _formulas(el):
        used.formula(text, is_list=el.get("type") == "list")
        if boxes and text:
            tracker.condition(sheet, boxes, text, strict=False)


_TEXT_RULES = {"containsText": "*{}*", "notContainsText": "*{}*", "beginsWith": "{}*",
               "endsWith": "*{}"}
_NO_TEXT_RULES = {"containsBlanks", "notContainsBlanks", "containsErrors", "notContainsErrors"}


def _scan_conditions(el, sheet: str, used: _UsedByFormulas, tracker) -> None:
    boxes = _areas(el)
    if not boxes:
        return
    for rule in el.iter("{*}cfRule"):
        kind, texts = rule.get("type"), _formulas(rule)
        for text in texts:
            used.formula(text)
        if kind in _TEXT_RULES and rule.get("text"):
            used.literal(_TEXT_RULES[kind].format(rule.get("text")))
            continue
        if kind in _NO_TEXT_RULES:
            continue
        whole = kind in ("duplicateValues", "uniqueValues") or kind in _TEXT_RULES
        if kind == "cellIs":
            literal = {tracker.book.literal_kind(t) for t in texts}
            if literal == {"num"} or literal == {"text"} and \
                    rule.get("operator") in ("equal", "notEqual"):
                continue                         # compared with a kept literal
            whole = True
        if whole:
            for box in boxes:
                tracker.protect(sheet, box)
        for text in filter(None, texts):
            tracker.condition(sheet, boxes, text)


def _keep_protected(zf, regions: dict, worksheets: dict, strings: list,
                    used: _UsedByFormulas) -> None:
    """The text of a protected cell is kept wherever it occurs, so that equal
    texts stay equal."""
    if not any(True for _ in regions):
        return
    shared: list[str] = []
    if "xl/sharedStrings.xml" in strings:
        shared = ["".join(_texts(g)) for g in _string_groups(_parse(zf, "xl/sharedStrings.xml"))]
    for part, sheet in worksheets.items():
        region = regions.get(sheet.casefold())
        if region is None:
            continue
        inline = ["".join(_texts(g)) for g in _string_groups(_parse(zf, part))] \
            if part in strings else []
        for row, col, text in _text_cells(zf, part, shared, inline):
            if (row, col) in region and not _fixed(text):
                used.exact.add(_norm(text))


def _blank(nodes: list) -> None:
    for node in nodes:
        node.text = ""


def _xlsx_drawings(names: list[str]) -> list[str]:
    return [n for n in names
            if n.startswith("xl/drawings/") and n.endswith(".xml") and n.count("/") == 2]


def _prepare_xlsx(source: bytes) -> bytes:
    """The copy sent to the engine: with ids, and without the texts that must
    not change.

    That saves model calls, and the engine treats a chunk that comes back
    unchanged (a list of tags or numbers) as a failed translation.  The copy
    is never given out."""
    parts, digest = {}, _digest(source)
    with _open(source) as zf:
        scan = _scan_workbook(zf)
        for number, name in enumerate(scan.strings):
            root = _parse(zf, name)
            groups = _string_groups(root)
            _mark(groups, f"{digest}.{number}")
            for nodes in groups:
                whole = "".join(_texts(nodes))
                if _fixed(whole) or whole in scan.used:
                    _blank(nodes)
            parts[name] = _dump(root)
        for name in scan.tables:
            root = _parse(zf, name)
            for col in root.iter(f"{{{_S}}}tableColumn"):
                col.set("name", "")             # renamed after the header cells
            parts[name] = _dump(root)
        for number, name in enumerate(_xlsx_drawings(zf.namelist())):
            root = _parse(zf, name)
            _prepare_drawing(root, f"{digest}.d{number}")
            parts[name] = _dump(root)
        return _rewrite(zf, parts)


def _same_cells(a: zipfile.ZipFile, b: zipfile.ZipFile, worksheets: Iterable[str],
                groups: dict, where: dict) -> None:
    """Every cell must show the string that has the ids of its source string.

    Order and indexes of the shared strings may differ, the text at a cell
    address may not."""
    shared = "xl/sharedStrings.xml"

    def numbers(part: str) -> list[tuple]:
        return [(part, i if g else -1) for i, g in enumerate(groups.get(part, ()))]

    for name in worksheets:
        mine = _text_cells(a, name, numbers(shared), numbers(name))
        theirs = _text_cells(b, name, [(shared, i) for i in where.get(shared, ())],
                             [(name, i) for i in where.get(name, ())])
        if any(x != y for x, y in zip_longest(mine, theirs)):
            raise Mismatch("cells")


def _merge_xlsx(source: bytes, result: bytes, report: _Report) -> bytes:
    digest = _digest(source)
    with _open(source) as a, _open(result) as b:
        names = a.namelist()
        if sorted(names) != sorted(b.namelist()):
            raise Mismatch("parts")
        scan = _scan_workbook(a)
        used = scan.used
        roots, cells = {}, []         # cells: (nodes, source, new, lost; None: refused)
        groups, where = {}, {}
        for number, n in enumerate(scan.strings):
            roots[n] = _parse(a, n)
            groups[n] = _string_groups(roots[n])
            found, where[n] = _match(groups[n], _string_groups(_parse(b, n)),
                                     f"{digest}.{number}")
            for nodes, translated in zip(groups[n], found):
                old = _texts(nodes)
                whole = "".join(old)
                if _fixed(whole) or whole in used:
                    _must_be_blank(translated)
                    new, lost = old, 0
                else:
                    new, lost = _merge_texts(old, _texts(translated), langs=report.langs)
                    if report.refuse(whole, "".join(new)):
                        new, lost = old, None
                cells.append((nodes, old, new, lost))
        _same_cells(a, b, scan.sheets, groups, where)

        # a translation must not start to match a literal of a formula
        used.exact |= {_norm("".join(old)) for _, old, new, _ in cells
                       if old != new and "".join(new) in used}

        table_roots = {n: _parse(a, n) for n in scan.tables}
        final = _settle_table_names(table_roots.values(), cells, used)

        for nodes, old, new, lost in cells:
            whole = "".join(old)
            if lost is None:
                continue
            if not _fixed(whole) and whole in used:
                report.m.kept_for_formulas += 1
                continue
            report.text(whole, "".join(new), lost)
            for node, text in zip(nodes, new):
                _set_cell_text(node, text)
        parts = {n: _dump(r) for n, r in roots.items()}

        for n, root in table_roots.items():
            changed = False
            for col in _header_columns(root):
                for attr in ("name", "totalsRowLabel"):
                    new = final.get(_norm(col.get(attr) or ""))
                    if new is not None and new != col.get(attr):
                        col.set(attr, new.replace("\n", "_x000a_"))
                        changed = True
            if changed:
                parts[n] = _dump(root)

        for number, n in enumerate(_xlsx_drawings(names)):
            new = _merge_drawing(_parse(a, n), _parse(b, n), f"{digest}.d{number}", report)
            if new is not None:
                parts[n] = new
        return _rewrite(a, parts)


def _header_columns(root) -> list:
    if root.get("headerRowCount") == "0":
        return []
    return list(root.iter(f"{{{_S}}}tableColumn"))


def _settle_table_names(tables, cells, used: _UsedByFormulas) -> dict:
    """New table column names by normalized source name.

    Excel requires a column name to equal the text of its header cell and to
    be unique in the table.  Names for which that cannot hold go to ``used``,
    so that the cell and the column both keep the source text."""
    final: dict[str, Optional[str]] = {}
    for _, old, new, _lost in cells:
        key, text = _norm("".join(old)), "".join(new)
        # one text translated in two ways: no single name fits both
        final[key] = text if final.get(key, text) == text else None
    columns = [[_norm(c.get("name") or "") for c in _header_columns(t)] for t in tables]
    while True:
        for key in [k for k in final if k in used]:
            del final[key]
        bad = set()
        for names in columns:
            seen: dict[str, str] = {}
            for name in names:
                new = final.get(name, name)
                if new is None or not new.strip() or len(new) > 255 \
                        or new != new.strip() or _norm(new) in seen:
                    bad.add(name)
                    bad.add(seen.get(_norm(new or ""), name))
                else:
                    seen[_norm(new)] = name
        bad = {n for n in bad if n in final}
        if not bad:
            return {k: v for k, v in final.items() if v is not None}
        used.exact |= bad


def _prepare_drawing(root, prefix: str) -> None:
    groups = _paragraphs(root)
    _mark(groups, prefix)
    for nodes in groups:
        if _fixed("".join(_texts(nodes))):
            _blank(nodes)


def _merge_drawing(src, out, prefix: str, report: _Report) -> Optional[bytes]:
    """DrawingML part (slide, notes, XLSX text boxes); None if unchanged."""
    groups = _paragraphs(src)
    found, _ = _match(groups, _paragraphs(out), prefix)
    changed = False
    for nodes, translated in zip(groups, found):
        old = _texts(nodes)
        whole = "".join(old)
        if _fixed(whole):
            _must_be_blank(translated)
            continue
        new, lost = _merge_texts(old, _texts(translated), _joined(nodes), report.langs)
        if report.refuse(whole, "".join(new)):
            continue
        report.text(whole, "".join(new), lost)
        for node, before, after in zip(nodes, old, new):
            if before != after:
                changed = True
                node.text = _CONTROL.sub("", after)
                _set_language(node, report.langs[1])
    return _dump(src) if changed else None


def _joined(nodes) -> list[bool]:
    """Runs that the engine takes as one segment with the previous run: next
    to it, with text and with the same look (see ``_prepare_pptx``)."""
    out = [False] * len(nodes)
    for i in range(1, len(nodes)):
        a, b = nodes[i - 1].getparent(), nodes[i].getparent()
        out[i] = bool(b.getprevious() is a and nodes[i - 1].text and nodes[i].text
                      and a.tag == b.tag == f"{{{_A}}}r"
                      and _run_look(a.find(f"{{{_A}}}rPr")) == _run_look(b.find(f"{{{_A}}}rPr")))
    return out


# Proofing languages of Office for the languages of the page.  The tag of the
# engine is not used: DocuTranslate 1.7.11 knows eight languages and marks text
# in every other one, Ukrainian too, as en-US.
_PROOFING = {
    "Arabic": "ar-SA", "Bulgarian": "bg-BG", "Chinese": "zh-CN", "Czech": "cs-CZ",
    "Danish": "da-DK", "Dutch": "nl-NL", "English": "en-US", "Esperanto": "eo",
    "Finnish": "fi-FI", "French": "fr-FR", "German": "de-DE", "Greek": "el-GR",
    "Gujarati": "gu-IN", "Hebrew": "he-IL", "Hindi": "hi-IN", "Hungarian": "hu-HU",
    "Indonesian": "id-ID", "Italian": "it-IT", "Japanese": "ja-JP", "Korean": "ko-KR",
    "Latin": "la", "Persian": "fa-IR", "Polish": "pl-PL", "Portuguese": "pt-PT",
    "Romanian": "ro-RO", "Russian": "ru-RU", "Slovak": "sk-SK", "Spanish": "es-ES",
    "Swedish": "sv-SE", "Tagalog": "fil-PH", "Thai": "th-TH", "Turkish": "tr-TR",
    "Ukrainian": "uk-UA", "Vietnamese": "vi-VN",
}


def _set_language(node, language: str) -> None:
    """Proofing language of a translated run.  The marks of the check of the
    source text (``err``, ``dirty``) no longer hold and go."""
    run, lang = node.getparent(), _PROOFING.get(language)
    if not lang or run.tag != f"{{{_A}}}r":
        return
    props = run.find(f"{{{_A}}}rPr")
    if props is None:
        props = etree.Element(f"{{{_A}}}rPr")
        run.insert(0, props)
    props.set("lang", lang)
    for mark in ("err", "dirty"):
        props.attrib.pop(mark, None)


# ── PPTX ────────────────────────────────────────────────────────────────────
def _slide_parts(zf: zipfile.ZipFile) -> list[str]:
    """Parts with text in a stable order.  The engine's writer renumbers the
    slides, so they are found by their place in the presentation."""
    main = "ppt/presentation.xml"
    rels = _rels(zf, main)
    slides, others = [], []
    for el in _parse(zf, main).iter(f"{{{_P}}}sldId"):
        kind, part = rels.get(el.get(f"{{{_R}}}id"), ("", ""))
        if kind != "slide":
            raise Mismatch("slide list")
        notes = [p for k, p in _rels(zf, part).values() if k == "notesSlide"]
        slides += [part] + (notes or [""])
    masters = [p for k, p in rels.values() if k == "slideMaster"]
    for master in masters:
        others += [master] + [p for k, p in _rels(zf, master).values() if k == "slideLayout"]
    return slides + sorted(others)


def _run_look(props) -> bytes:
    """Everything visible in run properties (or a link), as a comparable key."""
    if props is None:
        return b""
    attrs = sorted((k, v) for k, v in props.attrib.items()
                   if k not in ("lang", "altLang", "dirty", "err", "smtClean", "smtId", "bmk",
                                "noProof") and not (k in ("b", "i") and v in ("0", "false"))
                   and (k, v) not in (("u", "none"), ("strike", "noStrike"), ("baseline", "0")))
    children = b"".join(etree.tostring(c, method="c14n") for c in props
                        if isinstance(c.tag, str) and etree.QName(c).localname != "extLst")
    return repr(attrs).encode() + children if attrs or children else b""


def _prepare_pptx(source: bytes) -> bytes:
    """The copy sent to the engine: run properties are replaced by one marker
    (``baseline``) per distinct look.  The engine joins neighbouring runs with
    the same marker into one segment and keeps the others apart, which it does
    not do for bold, italic and underline.  The copy is never given out."""
    parts, digest = {}, _digest(source)
    with _open(source) as zf:
        for number, name in enumerate(_slide_parts(zf)):
            if not name or name in parts:
                continue
            root = _parse(zf, name)
            looks: dict[bytes, int] = {b"": 0}
            for run in root.iter(f"{{{_A}}}r"):
                props = run.find(f"{{{_A}}}rPr")
                code = looks.setdefault(_run_look(props), len(looks))
                if props is not None:
                    run.remove(props)
                run.insert(0, etree.Element(f"{{{_A}}}rPr", baseline=str(code)))
            _prepare_drawing(root, f"{digest}.{number}")
            parts[name] = _dump(root)
        return _rewrite(zf, parts)


def _merge_pptx(source: bytes, result: bytes, report: _Report) -> bytes:
    with _open(source) as a, _open(result) as b:
        src, out = _slide_parts(a), _slide_parts(b)
        if [bool(x) for x in src] != [bool(x) for x in out]:
            raise Mismatch("slides")
        parts, digest = {}, _digest(source)
        for number, (mine, theirs) in enumerate(zip(src, out)):
            if mine and mine not in src[:number]:
                # the ids name the place of the slide: a swapped slide fails
                new = _merge_drawing(_parse(a, mine), _parse(b, theirs),
                                     f"{digest}.{number}", report)
                if new is not None:
                    parts[mine] = new
        return _rewrite(a, parts)


# ── public API ──────────────────────────────────────────────────────────────
def prepare(source: bytes, fmt: str) -> bytes:
    """The package to send to the engine.  Raises :class:`Mismatch` if the
    source cannot be read (:class:`UnsafeFormulas` if its formulas cannot be
    followed), so a bad file fails before any model call."""
    from adapters import docx_merge
    return {"docx": docx_merge.prepare, "xlsx": _prepare_xlsx,
            "pptx": _prepare_pptx}[fmt](source)


def merge(source: bytes, result: bytes, fmt: str,
          lang_from: str = "", lang_to: str = "") -> Merged:
    """The source package with the texts of ``result``."""
    from adapters import docx_merge
    engine: Callable = {"docx": docx_merge.merge, "xlsx": _merge_xlsx,
                        "pptx": _merge_pptx}[fmt]
    report = _Report(lang_from, lang_to)
    report.m.data = engine(source, result, report)
    return report.m
