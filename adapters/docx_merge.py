"""Translate the texts of a DOCX package and leave everything else alone.

DocuTranslate rewrites the runs of a document itself: it joins runs that
differ only in bold, italic, size or colour, and the model's spelling of the
numbers ("1234", "0,35") goes into the file unchecked.  So, as for XLSX and
PPTX (``ooxml_merge``), the engine gets a copy that is never given out and its
file is used only as a list of translated texts.

The copy is a plain document with one paragraph per segment and an id on
every paragraph: no images, tables, headers or formatting, which the model
does not need.  A lost, repeated or unknown id raises :class:`Mismatch`.

A segment is the text of neighbouring runs that look the same.  Tabs, line
breaks, fields, notes, formulas, images, links and tracked changes separate
segments, so they stay where they were.  Texts without words and single codes
are not sent.

A sentence with a bold or linked part consists of several segments, and a
model translates half a sentence badly.  So the engine gets such a sentence as
a whole and also its segments.  If every part with an own look can be found in
the translated sentence, exactly once and in the same order, the sentence is
used; otherwise the segments are.  No part ever loses its look.

Numbers are written as in the source.  Word often cuts a number in several
runs; if the parts look the same they are one segment.  If they do not (a bold
"12" and a plain ".5"), the parts are kept out of the text for the model and
stay as they are.  Values and units are compared for the whole paragraph; if
content was lost or a value changed for certain (``integrity``), the whole
paragraph keeps the source text.

A translated run gets the proofing language of the translation, or Word would
check Ukrainian words with the dictionary of the source.  Saved results of the
last check (``proofErr``, ``proofState``) are about the source text and go.
"""

from __future__ import annotations

import io
import re
import zipfile
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from itertools import groupby, pairwise
from os.path import commonprefix
from typing import Iterator, Optional
from xml.sax.saxutils import escape

from lxml import etree

from adapters import ooxml_merge as m
from postprocess import restore_numbers
from text_adapter import checks, quantities

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MAIN = "word/document.xml"
_PARTS = ("header", "footer", "footnotes", "endnotes")


def _w(*names: str) -> frozenset:
    return frozenset(f"{{{_W}}}{n}" for n in names)


_P, _R, _T, _RPR = (f"{{{_W}}}{n}" for n in ("p", "r", "t", "rPr"))
_NO_BREAK_HYPHEN, _SOFT_HYPHEN = f"{{{_W}}}noBreakHyphen", f"{{{_W}}}softHyphen"
# marks without a visible place in the text
_MARKS = _w("pPr", "proofErr", "bookmarkStart", "bookmarkEnd", "commentRangeStart",
            "commentRangeEnd", "permStart", "permEnd")
_RUN_MARKS = _w("rPr", "lastRenderedPageBreak", "commentReference", "annotationRef")
_INSIDE = _w("hyperlink", "ins", "moveTo", "smartTag", "sdt", "sdtContent", "fldSimple",
             "customXml", "dir", "bdo")
_REMOVED = _w("del", "moveFrom")
_TABS, _BREAKS = _w("tab", "ptab"), _w("br", "cr")
_OBJECT = "\ufffc"
# run properties that change nothing one can see in Latin or Cyrillic text
_INVISIBLE = _w("lang", "noProof", "bCs", "iCs", "szCs", "rPrChange")
_SEEN_ON_SPACES = _w("u", "strike", "dstrike", "shd", "highlight", "bdr", "effect")
_HINT = f"{{{_W}}}hint"
_LANG, _PROOF_ERR = f"{{{_W}}}lang", f"{{{_W}}}proofErr"
# what may follow w:lang in the run properties
_AFTER_LANG = _w("eastAsianLayout", "specVanish", "oMath", "rPrChange")
# w:lang has a language for each kind of script; "val" is that of the others
_SCRIPT = {**dict.fromkeys(("Chinese", "Japanese", "Korean"), "eastAsia"),
           **dict.fromkeys(("Arabic", "Gujarati", "Hebrew", "Hindi", "Persian", "Thai"), "bidi")}
_VERT = f"{{{_W}}}vertAlign"


# ── reading a paragraph ─────────────────────────────────────────────────────
@dataclass
class _Segment:
    holder: object                                    # parent of the runs
    look: Optional[tuple] = None                      # None: only spaces so far
    raised: bool = False                              # sub- or superscript
    atoms: list = field(default_factory=list)         # (element, its text)
    head: int = 0                 # characters of a number that began before
    tail: int = 0                 # ... and of one that goes on after it

    @property
    def text(self) -> str:
        return "".join(t for _, t in self.atoms)

    @property
    def middle(self) -> str:
        """What the model may see and change."""
        text = self.text
        return text[self.head:len(text) - self.tail]


def _key(el) -> tuple:
    return (el.tag, tuple(sorted((k, v) for k, v in el.attrib.items() if k != _HINT)),
            tuple(_key(c) for c in el if isinstance(c.tag, str)))


def _look(props) -> tuple:
    if props is None:
        return ()
    keys = (_key(c) for c in props if isinstance(c.tag, str) and c.tag not in _INVISIBLE)
    return tuple(sorted((k for k in keys if k[1] or k[2] or k[0] != f"{{{_W}}}rFonts"),
                        key=repr))


class _Paragraph:
    """Segments of a paragraph and what stands between them."""

    def __init__(self, p) -> None:
        self.parts: list = []                          # _Segment or str
        self._open: Optional[_Segment] = None
        self._walk(p)
        self._split_tokens()

    @property
    def segments(self) -> list[_Segment]:
        return [x for x in self.parts if isinstance(x, _Segment)]

    def _walk(self, holder) -> None:
        for el in holder:
            if not isinstance(el.tag, str) or el.tag in _MARKS:
                continue
            if el.tag == _R:
                self._run(el, holder)
            elif el.tag in _INSIDE:
                self._break("")
                self._walk(el)
                self._break("")
            else:
                self._break("" if el.tag in _REMOVED else _OBJECT)

    def _break(self, text: str) -> None:
        self._open = None
        if text:
            self.parts.append(text)

    def _run(self, run, holder) -> None:
        props = run.find(_RPR)
        look = None
        for el in run:
            if not isinstance(el.tag, str) or el.tag in _RUN_MARKS:
                continue
            if el.tag == _T:
                text = el.text or ""
            elif el.tag == _NO_BREAK_HYPHEN:
                text = "-"
            elif el.tag == _SOFT_HYPHEN:
                text = ""
            else:
                self._break("\t" if el.tag in _TABS else
                            "\n" if el.tag in _BREAKS else _OBJECT)
                continue
            if look is None:
                look = _look(props)
            self._add(el, text, holder, look)

    def _add(self, el, text: str, holder, look: tuple) -> None:
        seg = self._open
        # the look of a space matters only if it is underlined, shaded, ...
        plain = not text.strip() and not any(k[0] in _SEEN_ON_SPACES for k in look)
        if seg is None or seg.holder is not holder or \
                not plain and seg.look is not None and seg.look != look or \
                not plain and seg.look is None and any(k[0] in _SEEN_ON_SPACES for k in look):
            seg = self._open = _Segment(holder)
            self.parts.append(seg)
        if not plain and seg.look is None:
            seg.look, seg.raised = look, any(k[0] == _VERT for k in look)
        seg.atoms.append((el, text))

    def _split_tokens(self) -> None:
        """Keep numbers and codes that go over the border of a segment."""
        whole, places, pos = [], [], 0
        for part in self.parts:
            text = part if isinstance(part, str) else part.text
            if not isinstance(part, str):
                places.append((pos, pos + len(text), part))
            whole.append(text)
            pos += len(text)
        self.whole = "".join(whole)
        if len(places) < 2:
            return
        starts, ends = [x[0] for x in places], [x[1] for x in places]
        spans = [x.span() for x in quantities.NUM.finditer(self.whole)]
        numbers = len(spans)
        spans += [x.span() for x in re.finditer(r"[A-Z0-9][A-Z0-9./\-_:+]*", self.whole)
                  if m._CODE.fullmatch(x[0]) and not _is_quantity(x[0])]
        for n, (a, b) in enumerate(spans):
            touched = places[bisect_right(ends, a):bisect_left(starts, b)]
            if len(touched) < 2 or n >= numbers and len({s.raised for *_, s in touched}) > 1:
                continue                          # "m" and a raised "3" are a unit
            for start, end, seg in touched:
                if a < start:
                    seg.head = max(seg.head, min(b, end) - start)
                if b > end:
                    seg.tail = max(seg.tail, end - max(a, start))
        for _, _, seg in places:
            if seg.head + seg.tail >= len(seg.text):
                seg.head, seg.tail = len(seg.text), 0


def _is_quantity(token: str) -> bool:
    """"12MPa" is a value with a unit, not a code."""
    found = quantities.find(token)
    return len(found) == 1 and bool(found[0].unit) and found[0].unit_end == len(token)


def _paragraphs(root) -> Iterator[_Paragraph]:
    """Every paragraph, also in tables, text boxes and content controls."""
    for p in root.iter(_P):
        yield _Paragraph(p)


def _wanted(seg: _Segment) -> bool:
    return not m._fixed(seg.middle)


def _chains(paragraph: _Paragraph) -> Iterator[list[_Segment]]:
    """Segments with nothing between them."""
    for solid, items in groupby(paragraph.parts, lambda x: isinstance(x, _Segment)):
        if solid:
            yield list(items)


_MAX_LOOKS = 40                  # a "sentence" of more parts is not worth it


def _requests(chain: list[_Segment]) -> list[str]:
    """Texts to translate for a chain: the sentence if it has several looks,
    then every segment with words."""
    pieces = [seg.middle.strip() for seg in chain if _wanted(seg)]
    if pieces and 1 < len(chain) <= _MAX_LOOKS and all(seg.text.strip() for seg in chain):
        return ["".join(seg.text for seg in chain).strip()] + pieces
    return pieces


def _text_parts(zf: zipfile.ZipFile) -> list[str]:
    names = set(zf.namelist())
    found = {part for kind, part in m._rels(zf, _MAIN).values()
             if kind in _PARTS and part in names}
    return [_MAIN] + sorted(found - {_MAIN})


# ── the copy for the engine ─────────────────────────────────────────────────
_PLAIN = {
    "[Content_Types].xml":
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.wordprocessingml.document.main+xml"/></Types>',
    "_rels/.rels":
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="word/document.xml"/></Relationships>',
}


def prepare(source: bytes) -> bytes:
    digest, texts = m._digest(source), []
    with m._open(source) as zf:
        for name in _text_parts(zf):
            root = m._parse(zf, name)
            if root.tag.rpartition("}")[0] != "{" + _W:
                raise m.Mismatch("not WordprocessingML")
            for paragraph in _paragraphs(root):
                for chain in _chains(paragraph):
                    texts += _requests(chain)
    body = "".join(f'<w:p {m._ID}="{digest}.{n}"><w:r><w:t xml:space="preserve">{escape(t)}'
                   "</w:t></w:r></w:p>" for n, t in enumerate(texts))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in _PLAIN.items():
            zf.writestr(name, content)
        zf.writestr(_MAIN, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                           f'<w:document xmlns:w="{_W}"><w:body>{body}</w:body></w:document>')
    return out.getvalue()


def _translations(result: bytes, digest: str) -> dict[int, str]:
    out: dict[int, str] = {}
    with m._open(result) as zf:
        for p in m._parse(zf, _MAIN).iter(_P):
            text = "".join(t.text or "" if t.tag == _T else " "
                           for t in p.iter(_T, *_TABS, *_BREAKS))
            found = re.fullmatch(rf"{digest}\.(\d{{1,9}})", p.get(m._ID) or "")
            if found is None or int(found[1]) in out:
                raise m.Mismatch("text ids")
            out[int(found[1])] = m._CONTROL.sub("", text)
    return out


# ── the result ──────────────────────────────────────────────────────────────
def merge(source: bytes, result: bytes, report: "m._Report") -> bytes:
    translated = _translations(result, m._digest(source))
    parts, number = {}, 0
    with m._open(source) as zf:
        for name in _text_parts(zf):
            root, changed = m._parse(zf, name), False
            for paragraph in _paragraphs(root):
                new, lost = {}, 0                  # id of a segment -> its text
                for chain in _chains(paragraph):
                    answers = []
                    for _ in _requests(chain):
                        if number not in translated:
                            raise m.Mismatch("text ids")
                        answers.append(translated.pop(number))
                        number += 1
                    if answers:
                        texts, missed = _new_texts(chain, answers, report.langs)
                        new.update((id(seg), t) for seg, t in zip(chain, texts))
                        lost += missed
                after = "".join(p if isinstance(p, str) else new.get(id(p), p.text)
                                for p in paragraph.parts)
                if report.refuse(paragraph.whole, after):
                    continue
                report.text(paragraph.whole, after, lost)
                for seg in paragraph.segments:
                    if new.get(id(seg), seg.text) != seg.text:
                        _set_language(_write(seg, new[id(seg)]), report.langs[1])
                        changed = True
            if changed:
                for mark in list(root.iter(_PROOF_ERR)):
                    mark.getparent().remove(mark)
                parts[name] = m._dump(root)
        if translated:
            raise m.Mismatch("text ids")
        if parts:
            parts.update(_unproofed_settings(zf))
        return m._rewrite(zf, parts)


def _unproofed_settings(zf: zipfile.ZipFile) -> dict[str, bytes]:
    """The settings without the note that the text has been proofread."""
    names = set(zf.namelist())
    for kind, part in m._rels(zf, _MAIN).values():
        if kind == "settings" and part in names:
            root = m._parse(zf, part)
            states = root.findall(f"{{{_W}}}proofState")
            for state in states:
                root.remove(state)
            return {part: m._dump(root)} if states else {}
    return {}


def _set_language(run, language: str) -> None:
    tag = m._PROOFING.get(language)
    if not tag:
        return
    props = run.find(_RPR)
    if props is None:
        props = etree.Element(_RPR)
        run.insert(0, props)
    lang = props.find(_LANG)
    if lang is None:
        lang = etree.Element(_LANG)
        at = next((i for i, el in enumerate(props) if el.tag in _AFTER_LANG), len(props))
        props.insert(at, lang)
    lang.set(f"{{{_W}}}{_SCRIPT.get(language, 'val')}", tag)


def _spell(source: str, text: str, langs: tuple) -> str:
    """``text`` with the numbers and the outer spaces of ``source``."""
    text = quantities.restore_spelling(source, restore_numbers(source, text.strip()), *langs)
    return (source[:len(source) - len(source.lstrip())] + text
            + source[len(source.rstrip()):])


def _new_texts(chain: list[_Segment], answers: list[str], langs: tuple) -> tuple[list, int]:
    """New text of every segment and how many translations got lost."""
    whole = answers.pop(0) if len(answers) > sum(map(_wanted, chain)) else ""
    pieces, lost, rest = [], 0, iter(answers)
    for seg in chain:
        answer = next(rest) if _wanted(seg) else None
        if answer is None or not answer.strip():
            lost += answer is not None
            pieces.append(seg.text)                   # keep the source text
        else:
            pieces.append(seg.text[:seg.head] + _spell(seg.middle, answer, langs)
                          + seg.text[len(seg.text) - seg.tail:])
    source = "".join(seg.text for seg in chain)
    if whole.strip() and len(source) <= m.MAX_COMPARED:
        sentence = _spell(source, whole, langs)
        placed = _place(chain, sentence, pieces)
        if placed and (lost or checks.compare(source, sentence, *langs).count
                       <= checks.compare(source, "".join(pieces), *langs).count):
            return placed, 0
    return pieces, lost


# ── a sentence with several looks ───────────────────────────────────────────
_TOKEN = re.compile(r"\w+")


def _same_word(a: str, b: str) -> bool:
    """Equal, or two forms of one word ("насос", "насоса")."""
    a, b = a.casefold(), b.casefold()
    if a == b:
        return True
    if min(len(a), len(b)) < 4 or re.search(r"\d", a + b):
        return False
    return len(commonprefix((a, b))) >= max(4, max(len(a), len(b)) - 3)


def _find_words(part: str, sentence: str) -> list[tuple[int, int]]:
    """Where ``part`` occurs in ``sentence``, also in another word form."""
    want = list(_TOKEN.finditer(part))
    have = list(_TOKEN.finditer(sentence))
    out = []

    def gap(text: str, a, b) -> str:
        return " ".join(text[a.end():b.start()].split())
    for i in range(len(have) - len(want) + 1 if want else 0):
        found = have[i:i + len(want)]
        if all(_same_word(a[0], b[0]) for a, b in zip(want, found)) and all(
                gap(part, *a) == gap(sentence, *b)
                for a, b in zip(pairwise(want), pairwise(found))):
            start, end = found[0].start(), found[-1].end()
            before, after = part[:want[0].start()].strip(), part[want[-1].end():].strip()
            if before and sentence.endswith(before, 0, start):
                start -= len(before)
            if after and sentence.startswith(after, end):
                end += len(after)
            out.append((start, end))
    return out


def _find_verbatim(text: str, whole: str, at: int, sentence: str) -> Optional[tuple[int, int]]:
    """A part that is not translated ("3" of "m3") by its turn among its like."""
    a = [x.start() for x in re.finditer(re.escape(text), whole)]
    b = [x.start() for x in re.finditer(re.escape(text), sentence)]
    if len(a) != len(b) or at not in a:
        return None
    start = b[a.index(at)]
    return start, start + len(text)


def _place(chain: list[_Segment], sentence: str, pieces: list[str]) -> Optional[list[str]]:
    """Cut the translated sentence into the texts of the segments; None if a
    part with its own look cannot be found with certainty."""
    weight: dict = {}
    for seg in chain:
        key = (id(seg.holder), seg.look)
        weight[key] = weight.get(key, 0) + len(seg.text)
    for main in sorted(weight, key=weight.get, reverse=True):
        out = _cut(chain, sentence, pieces, main)
        if out is not None:
            return out
    return None


def _cut(chain: list[_Segment], sentence: str, pieces: list[str],
         main: tuple) -> Optional[list[str]]:
    """The same with ``main`` as the plain look: its segments get what is left
    between the parts that were found."""
    whole = "".join(seg.text for seg in chain)
    out, pos, offset, gap = [""] * len(chain), 0, 0, None
    for i, (seg, piece) in enumerate(zip(chain, pieces)):
        if (id(seg.holder), seg.look) == main:
            if gap is not None:
                return None                            # two plain parts in a row
            gap = i
        else:
            text = seg.text.strip()
            if _wanted(seg):
                found = _find_words(piece.strip(), sentence) or _find_words(text, sentence)
                place = found[0] if len(found) == 1 else None
            else:
                place = _find_verbatim(text, whole, offset + seg.text.index(text), sentence)
            if place is None or place[0] < pos:
                return None
            between = sentence[pos:place[0]]
            if gap is not None:
                out[gap] = between
            elif between.strip():
                return None                            # words without a run for them
            else:
                place = (pos, place[1])
            out[i], pos, gap = sentence[place[0]:place[1]], place[1], None
        offset += len(seg.text)
    if gap is not None:
        out[gap] = sentence[pos:]
    elif sentence[pos:].strip():
        return None
    else:
        out[-1] += sentence[pos:]
    return out


def _write(seg: _Segment, text: str):
    """The first run with words gets the text and is returned.  Spaces around
    the segment that are runs of their own stay there."""
    atoms = list(seg.atoms)
    for i in (0, -1):
        while atoms and not atoms[i][1].strip():
            el, space = atoms.pop(i)
            if text.startswith(space) if i == 0 else text.endswith(space):
                text = text[len(space):] if i == 0 else text[:len(text) - len(space)]
            else:
                el.text = ""
    target = next((el for el, t in atoms if el.tag == _T and t.strip()), None)
    if target is None:                                 # only a hyphen
        target = etree.Element(_T)
        atoms[0][0].addprevious(target)
        atoms.append((target, ""))
    for el, _ in atoms:
        if el.tag == _T:
            el.text = text if el is target else ""
        else:
            el.getparent().remove(el)                  # hyphens of the source text
    target.set(m._XML_SPACE, "preserve")
    return target.getparent()
