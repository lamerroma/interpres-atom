"""Layout of a Polyglot translation: line and paragraph boundaries.

Models drop blank lines (TranslateGemma) or join lines, although the text is
complete.  The boundaries are put back from the source, but only where it is
certain which line of the translation belongs to which line of the source:

* both have the same number of lines (or as many lines as the source has
  paragraphs, when the source wraps its lines), or
* the line carries a unique section number or unique figures ("anchor") that
  the translation has too, in the same order.

A match is refused if anything speaks against it: other item numbers, a line
several times longer or shorter, figures that moved to a neighbouring line.
Positions in the text are never used.  Where nothing is certain, the text
stays as the model wrote it and the place is reported.  Only if the source has
the same boundary between all lines of such a block (a list, a run of
paragraphs), it is put between the lines of the translation as well: it is
right whichever line is missing.  ``polyglot_align`` then tells whether lines
were lost.

Only white space and list bullets change.  No word is added, removed or moved.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field

import polyglot_align
import polyglot_glossary
from text_adapter import quantities

_LINE = re.compile(r"\S[^\n]*")
_BLANK = re.compile(r"\n[^\S\n]*\n")
_BULLET = re.compile(r"(?:[-–—•·▪■◦○●‣*]|#{1,6})[^\S\n]+(?=\S)")
_NUMBERED = re.compile(r"(\d+(?:\.\d+)+|\d+(?=[.)]))[.)]?(?=\s+\S)")
_LETTERED = re.compile(r"\w\)\s")
_ENDED = re.compile(r"[.!?:;…。！？][\"'»”’)\]]*$")
_WRAP_MIN = 45                  # a shorter line was ended on purpose


@dataclass(frozen=True)
class Unit:
    """Lines of the source and the lines of the translation that belong to them."""
    source: str
    text: str
    paragraph: int              # number of the first and last source paragraph
    last_paragraph: int
    matched: bool = True        # False: only the whole block corresponds
    failed: str = ""            # "cut"/"empty": the source stands here
    # lines (paragraph, text) that have no translation; see ``certain``
    lost: tuple[tuple[int, str], ...] = ()
    named: bool = True          # it is certain which lines are lost
    certain: bool = True        # False: lines may be lost, it cannot be told


@dataclass
class Layout:
    text: str
    units: list[Unit] = field(default_factory=list)
    paragraphs: int = 0         # in the source
    model_paragraphs: int = 0   # as the model returned them
    result_paragraphs: int = 0
    restored: int = 0           # boundaries and bullets written as in the source


class _Lines:
    """Lines with text, and exactly what stands between them."""

    def __init__(self, text: str):
        spans = [(m.start(), m.start() + len(m.group().rstrip())) for m in _LINE.finditer(text)]
        self.body = [text[a:b] for a, b in spans]
        self.gap = [text[a[1]:b[0]] for a, b in zip(spans, spans[1:])]

    def blank_after(self, i: int) -> bool:
        return i < len(self.gap) and bool(_BLANK.search(self.gap[i]))

    def paragraphs(self, a: int, b: int) -> list[tuple[int, int]]:
        out, start = [], a
        for i in range(a, b):
            if i + 1 == b or self.blank_after(i):
                out.append((start, i + 1))
                start = i + 1
        return out


def paragraph_count(text: str) -> int:
    return sum(1 for p in _BLANK.split(text) if p.strip())


def _number(line: str) -> str:
    m = _NUMBERED.match(line)
    return m.group(1) if m else ""


def _bullet(line: str) -> str:
    m = _BULLET.match(line)
    return m.group() if m else ""


def _similar_length(a: str, b: str) -> bool:
    return len(a) <= 3 * len(b) + 15 and len(b) <= 3 * len(a) + 15


class _Matcher:
    def __init__(self, source: _Lines, target: _Lines, lang_from: str, lang_to: str, reference=()):
        self.s, self.t = source, target
        self.languages, self.reference = (lang_from, lang_to), list(reference)
        self.s_latin = [polyglot_align.latin_marks(x) for x in source.body]
        self.t_latin = [polyglot_align.latin_marks(x) for x in target.body]
        self.s_keys = [self._keys(x, lang_from) for x in source.body]
        self.t_keys = [self._keys(x, lang_to) for x in target.body]

    @staticmethod
    def _keys(line: str, lang: str) -> Counter:
        return Counter(q.key.lstrip("-±") for q in quantities.find(line, lang))

    def _wrapped(self, a: int, b: int) -> bool:
        """Source lines a..b are one paragraph with line breaks inside."""
        lines = self.s.body[a:b]
        return all(len(x) >= _WRAP_MIN for x in lines[:-1]) \
            and not any(_bullet(x) or _number(x) or _LETTERED.match(x) for x in lines[1:])

    def _fits(self, pairs) -> bool:
        """Nothing speaks against these ((a, b), (c, d)) line ranges."""
        missing, extra = [], []
        for (a, b), (c, d) in pairs:
            first, new = self.s.body[a], self.t.body[c]
            if _number(new) != _number(first) and _number(new) and (
                    _number(first) or _number(new) not in self.s_keys[a]):
                return False
            if _number(first) and _bullet(new):
                return False
            if not _similar_length(" ".join(self.s.body[a:b]), " ".join(self.t.body[c:d])):
                return False
            mine = sum(self.s_keys[a:b], Counter())
            theirs = sum(self.t_keys[c:d], Counter())
            latin, new_latin = set().union(*self.s_latin[a:b]), set().union(*self.t_latin[c:d])
            missing.append({k for k in mine - theirs if len(k) > 1} | latin - new_latin)
            extra.append({k for k in theirs - mine if len(k) > 1} | new_latin - latin)
        # a figure or an abbreviation that left its line and is in one next to it: lines are shifted
        return not any(missing[i] & extra[j] for i in range(len(pairs)) if missing[i]
                       for j in range(max(0, i - 3), min(len(pairs), i + 4)) if i != j)

    def match(self, a: int, b: int, c: int, d: int) -> list[tuple]:
        """[(a, b, c, d, matched)]: source lines a..b are translated by c..d."""
        n, m = b - a, d - c
        if not n and not m:
            return []
        if not n or not m:
            return [(a, b, c, d, False)]
        ones = [((a + i, a + i + 1), (c + i, c + i + 1)) for i in range(n)]
        if n == m and (n == 1 or self._fits(ones)):
            return [(*x, *y, True) for x, y in ones]
        paragraphs = self.s.paragraphs(a, b)
        if len(paragraphs) == m and all(self._wrapped(*p) for p in paragraphs):
            pairs = [(p, (c + i, c + i + 1)) for i, p in enumerate(paragraphs)]
            if m == 1 or self._fits(pairs):
                return [(*x, *y, True) for x, y in pairs]
        theirs = self.t.paragraphs(c, d)
        if len(paragraphs) == len(theirs) > 1:
            pairs = list(zip(paragraphs, theirs))
            if self._fits(pairs):
                return [u for x, y in pairs for u in self.match(*x, *y)]
        if len(paragraphs) == len(theirs) == 1 and self._wrapped(a, b):
            return [(a, b, c, d, True)]            # wrapped at other places
        anchors = self._anchors(a, b, c, d)
        if not anchors:
            return [(a, b, c, d, False)]
        out = []
        for i, j in anchors:
            out += self.match(a, i, c, j)
            out.append((i, i + 1, j, j + 1, True))
            a, c = i + 1, j + 1
        return out + self.match(a, b, c, d)

    def _anchors(self, a: int, b: int, c: int, d: int) -> list[tuple[int, int]]:
        """Lines with a mark that is unique on both sides, in the same order."""
        def marks(lines, keys, latin, start, end):
            seen: dict = {}
            for i in range(start, end):
                figures = tuple(sorted(keys[i].elements()))
                for mark in (("n", _number(lines.body[i])), ("f", figures),
                             ("l", tuple(sorted(latin[i])))):
                    if mark[0] != "f" and mark[1] or \
                            mark[0] == "f" and len(figures) > 1 and len("".join(figures)) > 3:
                        seen.setdefault(mark, []).append(i)
            return {k: v[0] for k, v in seen.items() if len(v) == 1}
        mine = marks(self.s, self.s_keys, self.s_latin, a, b)
        theirs = marks(self.t, self.t_keys, self.t_latin, c, d)
        partner: dict[int, set] = {}
        for k in mine.keys() & theirs.keys():
            partner.setdefault(mine[k], set()).add(theirs[k])
        pairs = [(i, j) for i, js in sorted(partner.items()) if len(js) == 1 for j in js
                 if self._fits([((i, i + 1), (j, j + 1))])]
        # longest run in the same order
        tails: list[int] = []
        ends: list[int] = []
        back: list[int] = []
        for p, (_, j) in enumerate(pairs):
            at = bisect_left(tails, j)
            back.append(ends[at - 1] if at else -1)
            if at == len(tails):
                tails.append(j)
                ends.append(p)
            else:
                tails[at], ends[at] = j, p
        out, p = [], ends[-1] if ends else -1
        while p >= 0:
            out.append(pairs[p])
            p = back[p]
        return out[::-1]

    def judge(self, a: int, b: int, c: int, d: int, ratio: float) -> polyglot_align.Verdict:
        """Lines a..b against c..d with the glossary terms they contain."""
        lang_from, lang_to = self.languages
        found = polyglot_glossary.find("\n".join(self.s.body[a:b]), self.reference, lang_from)
        terms = [f.term for f in found]

        def line(text: str, keys: Counter, latin: set, lang: str, target: bool):
            marks = {f"= {k}" for k in keys} | latin
            hits = polyglot_glossary.find(text, terms, lang, target=target) if terms else []
            covered = set()
            for f in hits:
                marks.add(f"term {terms.index(f.term)}")
                for s in f.surfaces:
                    covered |= polyglot_align.latin_marks(s + " x")
            # "NDE" as a term may be translated: it is not a second mark
            return polyglot_align.Line(len(text), Counter(marks - covered),
                                       polyglot_align.seams(text))
        return polyglot_align.compare(
            [line(self.s.body[i], self.s_keys[i], self.s_latin[i], lang_from, False) for i in range(a, b)],
            [line(self.t.body[j], self.t_keys[j], self.t_latin[j], lang_to, True) for j in range(c, d)],
            ratio)


def _with_bullet(source: str, line: str) -> str:
    """The list bullet of the source; numbers are never written, only checked."""
    want, have = _bullet(source), _bullet(line)
    if not want or _number(line):
        return line
    return want + line[len(have):]


def _self_ending(lines: list[str]) -> bool:
    """A line ends like a sentence or an item and the next one starts anew."""
    return any(_ENDED.search(x) and not y[:1].islower() for x, y in zip(lines, lines[1:]))


def _part(source: str, text: str, first_paragraph: int, lang_from: str, lang_to: str,
          reference=()) -> tuple[str, list[Unit], int]:
    s, t = _Lines(source), _Lines(text)
    number, paragraph = [], first_paragraph
    for i in range(len(s.body)):
        number.append(paragraph)
        paragraph += s.blank_after(i)
    matcher = _Matcher(s, t, lang_from, lang_to, reference)
    blocks = matcher.match(0, len(s.body), 0, len(t.body))
    ratio = _length_ratio(s, t, blocks)
    out, units, restored = "", [], 0
    done = 0                                # source lines written so far
    for a, b, c, d, matched in blocks:
        lines, gaps = t.body[c:d], t.gap[c:max(c, d - 1)]
        verdict = polyglot_align.Verdict(True)
        first = a
        if matched and b - a > max(1, d - c) and _self_ending(s.body[a:b]):
            # lines that end like sentences: a wrapped paragraph, or lines of their own?
            verdict = matcher.judge(a, b, c, d, ratio)
        if not matched:
            # a line that seems to be missing may have been joined to the line next to the block
            first, last = max(0, a - 1), min(len(s.body), b + 1)
            verdict = matcher.judge(first, last, max(0, c - 1), min(len(t.body), d + 1), ratio)
            inner = set(s.gap[a:b - 1])
            if len(inner) == 1 and d - c <= b - a and not verdict.split:
                restored += sum(g not in inner for g in gaps)
                gaps = [*inner] * len(gaps)
                bullets = {_bullet(x) for x in s.body[a:b]}
                if len(bullets) == 1:
                    marked = [_with_bullet(s.body[a], x) for x in lines]
                    restored += sum(x != y for x, y in zip(marked, lines))
                    lines = marked
        if matched and b - a == d - c == 1:
            marked = [_with_bullet(s.body[a], lines[0])]
            restored += marked != lines
            lines = marked
        block = "".join(x + g for x, g in zip(lines, [*gaps, ""]))
        if block and out:
            # between two units: as in the source, if the source has a boundary here
            gap = s.gap[a - 1] if b > a and a == done and a else t.gap[c - 1]
            restored += gap != t.gap[c - 1]
            out += gap
        out += block
        done = max(done, b)
        at = min(a, len(s.body) - 1)
        units.append(Unit(
            "\n".join(s.body[a:b]), "\n".join(t.body[c:d]), number[at], number[max(at, b - 1)], matched,
            lost=tuple((number[first + i], s.body[first + i]) for i in verdict.lost) if verdict.certain else (),
            named=verdict.named, certain=verdict.certain))
    return out, units, restored


def _length_ratio(s: _Lines, t: _Lines, blocks) -> float:
    """How long this translation is where the lines are known to correspond."""
    pairs = [(len(s.body[a]), len(t.body[c])) for a, b, c, d, matched in blocks
             if matched and b - a == d - c == 1]
    mine, theirs = sum(p[0] for p in pairs), sum(p[1] for p in pairs)
    return min(1.6, max(0.4, theirs / mine)) if mine >= 200 else 1.05


def restore(source: str, parts: list[dict], lang_from: str, lang_to: str, reference=()) -> Layout:
    """Put the translated parts together with the layout of ``source``.

    ``parts`` are ``{"source", "text", "status"}``; the sources are pieces of
    ``source`` in order.  Raises ``ValueError`` if they are not.  The glossary
    terms in ``reference`` help to recognise lines, they change nothing."""
    layout = Layout("", paragraphs=paragraph_count(source))
    model, pos, paragraph = [], 0, 1
    for part in parts:
        at = source.index(part["source"], pos)
        gap = source[pos:at]
        if gap.replace("\ufeff", "").strip():      # JavaScript trims a BOM too
            raise ValueError("a piece of the source is missing")
        if layout.units and _BLANK.search(gap):
            paragraph += 1
        if part["status"] == "ok":
            text, units, restored = _part(part["source"], part["text"], paragraph,
                                          lang_from, lang_to, reference)
            layout.restored += restored
        else:
            text = part["source"]
            units = [Unit(text, text, paragraph, paragraph + paragraph_count(text) - 1,
                          failed=part["status"])]
        model.append(part["text"])
        layout.text += gap + text
        layout.units += units
        pos = at + len(part["source"])
        paragraph += paragraph_count(part["source"]) - 1
    if source[pos:].replace("\ufeff", "").strip():
        raise ValueError("the end of the source is missing")
    layout.text += source[pos:]
    layout.model_paragraphs = paragraph_count("\n\n".join(model))
    layout.result_paragraphs = paragraph_count(layout.text)
    return layout


def inspect(source: str, text: str, lang_from: str, lang_to: str, reference=()) -> Layout:
    """The same comparison for a translation that must stay as it is."""
    body = source.strip()
    layout = restore(body, [{"source": body, "text": text, "status": "ok"}],
                     lang_from, lang_to, reference)
    layout.text, layout.restored = text, 0
    layout.result_paragraphs = layout.model_paragraphs
    return layout
