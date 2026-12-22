"""Put translated texts back into the *source* XLSX/PPTX package.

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
the source.  If the texts of the two files do not line up, :class:`Mismatch`
is raised and no document is given out.

All work is done in RAM.  Nothing is logged here.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from lxml import etree

from postprocess import restore_numbers
from text_adapter import checks

FORMATS = ("xlsx", "pptx")

_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_WORKSHEET = re.compile(r"xl/worksheets/[^/]+\.xml")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_LETTER = re.compile(r"[^\W\d_]")
# one word of capitals and digits: a tag, grade or part number
_CODE = re.compile(r"(?=[^\d]*\d)[A-Z0-9][A-Z0-9./\-_:+]*")


class Mismatch(Exception):
    """The two packages do not have the same text structure."""


@dataclass
class Merged:
    data: bytes = field(repr=False)
    segments: int = 0             # texts with words
    changed: int = 0              # of them, different from the source
    kept_for_formulas: int = 0    # left as in the source: formulas use them
    lost: int = 0                 # empty in the engine's file, source kept
    issues: list = field(default_factory=list, repr=False)   # checks.Issues

    @property
    def warnings(self) -> tuple:
        """Messages for the document's owner; they may quote its numbers."""
        from text_adapter.engine import number_warnings
        out = []
        if self.kept_for_formulas:
            out.append("Залишено як в оригіналі, бо на ці тексти посилаються формули "
                       f"або списки: {self.kept_for_formulas}.")
        if self.lost:
            out.append(f"Не перекладено (залишено оригінал), фрагментів: {self.lost}.")
        if self.segments and not self.changed:
            out.append("Жоден текст документа не змінився: перевірте мову перекладу.")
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
                 joined: Optional[list[bool]] = None) -> tuple[list[str], int]:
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
                new[i] = lead + restore_numbers(whole, out[i].strip()) + tail
                new[i + 1:end] = [""] * (end - i - 1)
        i = end
    return new, lost


class _Report:
    def __init__(self, lang_from: str, lang_to: str):
        self.langs = (lang_from, lang_to)
        self.m = Merged(b"")

    def text(self, src: str, new: str, lost: int = 0) -> None:
        if _fixed(src):
            return
        self.m.segments += 1
        self.m.changed += src != new
        self.m.lost += lost
        issue = checks.compare(src, new, *self.langs)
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
        if not _LETTER.search(value):
            return
        if re.search(r"(?<!~)[*?]", value):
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


_FORMULA_TAGS = {"f", "formula", "formula1", "formula2", "calculatedColumnFormula",
                 "totalsRowFormula", "definedName"}


def _scan_formulas(zf: zipfile.ZipFile, name: str, used: _UsedByFormulas) -> bool:
    """Collect what the formulas of a part use; True if it has inline strings."""
    inline = False
    in_list = False
    try:
        with zf.open(name) as fh:
            for event, el in etree.iterparse(fh, events=("start", "end"),
                                             resolve_entities=False, no_network=True,
                                             load_dtd=False, huge_tree=False):
                if not isinstance(el.tag, str):
                    continue
                tag = etree.QName(el).localname
                if event == "start":
                    inline = inline or (tag == "c" and el.get("t") == "inlineStr")
                    if tag == "dataValidation":
                        in_list = el.get("type") == "list"
                    continue
                if tag in _FORMULA_TAGS:
                    used.formula("".join(el.itertext()), is_list=in_list)
                elif tag == "cfRule" and el.get("text"):
                    used.literal(f"*{el.get('text')}*")
                elif tag in ("filter", "customFilter") and el.get("val"):
                    used.literal(el.get("val"))
                elif tag == "dataValidation":
                    in_list = False
                elif tag == "row":
                    el.clear()
                    while el.getprevious() is not None:
                        del el.getparent()[0]
    except (etree.XMLSyntaxError, zipfile.BadZipFile, KeyError) as e:
        raise Mismatch(type(e).__name__) from None
    return inline


def _scan_workbook(zf: zipfile.ZipFile) -> tuple[_UsedByFormulas, list, list]:
    """(texts used by formulas, table parts, parts with cell strings)."""
    names, used = zf.namelist(), _UsedByFormulas()
    tables = [n for n in names if n.startswith("xl/tables/") and n.endswith(".xml")]
    for n in ["xl/workbook.xml", *tables]:
        _scan_formulas(zf, n, used)
    strings = [n for n in names if n == "xl/sharedStrings.xml"]
    strings += [n for n in names if _WORKSHEET.fullmatch(n) and _scan_formulas(zf, n, used)]
    return used, tables, strings


def _prepare_xlsx(source: bytes) -> bytes:
    """The copy sent to the engine, without the texts that must not change.

    That saves model calls, and the engine treats a chunk that comes back
    unchanged (a list of tags or numbers) as a failed translation.  The copy
    is never given out."""
    parts = {}
    with _open(source) as zf:
        used, tables, with_strings = _scan_workbook(zf)
        for name in with_strings:
            root = parts[name] = _parse(zf, name)
            for nodes in _string_groups(root):
                whole = "".join(_texts(nodes))
                if _fixed(whole) or whole in used:
                    for node in nodes:
                        node.text = ""
        for name in tables:
            root = parts[name] = _parse(zf, name)
            for col in root.iter(f"{{{_S}}}tableColumn"):
                col.set("name", "")             # renamed after the header cells
        return _rewrite(zf, {n: _dump(r) for n, r in parts.items()})


def _merge_xlsx(source: bytes, result: bytes, report: _Report) -> bytes:
    with _open(source) as a, _open(result) as b:
        names = a.namelist()
        if sorted(names) != sorted(b.namelist()):
            raise Mismatch("parts")
        used, tables, with_strings = _scan_workbook(a)
        roots, cells = {}, []                    # cells: (nodes, source, new, lost)
        for n in with_strings:
            roots[n] = _parse(a, n)
            src, out = _string_groups(roots[n]), _string_groups(_parse(b, n))
            if [len(g) for g in src] != [len(g) for g in out]:
                raise Mismatch("strings")
            for nodes, translated in zip(src, out):
                old = _texts(nodes)
                new, lost = (old, 0) if _fixed("".join(old)) else \
                    _merge_texts(old, _texts(translated))
                cells.append((nodes, old, new, lost))

        table_roots = {n: _parse(a, n) for n in tables}
        final = _settle_table_names(table_roots.values(), cells, used)

        for nodes, old, new, lost in cells:
            whole = "".join(old)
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

        for n in names:
            if n.startswith("xl/drawings/") and n.endswith(".xml") and n.count("/") == 2:
                new = _merge_drawing(_parse(a, n), _parse(b, n), report)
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


def _merge_drawing(src, out, report: _Report) -> Optional[bytes]:
    """DrawingML part (slide, notes, XLSX text boxes); None if unchanged."""
    a, b = _paragraphs(src), _paragraphs(out)
    if [len(p) for p in a] != [len(p) for p in b]:
        raise Mismatch("paragraphs")
    changed = False
    for nodes, translated in zip(a, b):
        old = _texts(nodes)
        whole = "".join(old)
        if _fixed(whole):
            continue
        new, lost = _merge_texts(old, _texts(translated), _joined(nodes))
        report.text(whole, "".join(new), lost)
        for node, other, before, after in zip(nodes, translated, old, new):
            if before != after:
                changed = True
                node.text = _CONTROL.sub("", after)
                _copy_language(node, other)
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


def _copy_language(node, other) -> None:
    """Proofing language of a translated run, as set by the engine."""
    run, theirs = node.getparent(), other.getparent().find(f"{{{_A}}}rPr")
    lang = theirs.get("lang") if theirs is not None else None
    if not lang or run.tag != f"{{{_A}}}r":
        return
    props = run.find(f"{{{_A}}}rPr")
    if props is None:
        props = etree.Element(f"{{{_A}}}rPr")
        run.insert(0, props)
    props.set("lang", lang)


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
    parts = {}
    with _open(source) as zf:
        for name in dict.fromkeys(filter(None, _slide_parts(zf))):
            root = _parse(zf, name)
            looks: dict[bytes, int] = {b"": 0}
            for run in root.iter(f"{{{_A}}}r"):
                props = run.find(f"{{{_A}}}rPr")
                code = looks.setdefault(_run_look(props), len(looks))
                if props is not None:
                    run.remove(props)
                run.insert(0, etree.Element(f"{{{_A}}}rPr", baseline=str(code)))
            for nodes in _paragraphs(root):
                if _fixed("".join(_texts(nodes))):
                    for node in nodes:
                        node.text = ""
            parts[name] = _dump(root)
        return _rewrite(zf, parts)


def _merge_pptx(source: bytes, result: bytes, report: _Report) -> bytes:
    with _open(source) as a, _open(result) as b:
        src, out = _slide_parts(a), _slide_parts(b)
        if [bool(x) for x in src] != [bool(x) for x in out]:
            raise Mismatch("slides")
        parts = {}
        for mine, theirs in zip(src, out):
            if mine and mine not in parts:
                new = _merge_drawing(_parse(a, mine), _parse(b, theirs), report)
                if new is not None:
                    parts[mine] = new
        return _rewrite(a, parts)


# ── public API ──────────────────────────────────────────────────────────────
def prepare(source: bytes, fmt: str) -> bytes:
    """The package to send to the engine.  Raises :class:`Mismatch` if the
    source cannot be read, so a bad file fails before any model call."""
    return {"xlsx": _prepare_xlsx, "pptx": _prepare_pptx}[fmt](source)


def merge(source: bytes, result: bytes, fmt: str,
          lang_from: str = "", lang_to: str = "") -> Merged:
    """The source package with the texts of ``result``."""
    engine: Callable = {"xlsx": _merge_xlsx, "pptx": _merge_pptx}[fmt]
    report = _Report(lang_from, lang_to)
    report.m.data = engine(source, result, report)
    return report.m
