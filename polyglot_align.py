"""Were lines of the source lost in the translation, or only joined?

``polyglot_layout`` matches lines where that is certain.  For the rest this
module compares two explanations: "every line of the source is in the
translation, some are joined" and "at least one line is missing".  Both are
the cheapest alignment of the lines in order (dynamic programming as in
sentence alignment by Gale and Church); the cost of a pair grows

* with the difference between the expected and the actual length, and
* with marks of the source that the translation does not have: figures,
  abbreviations and designations, glossary terms, and
* if two lines are said to be joined, but the translation shows no seam
  (punctuation, "and", a capital letter) about where they would meet.

A loss is *confirmed* only if the best explanation without a loss is clearly
worse.  "Nothing is lost" is certain only if every joined line shows in the
length or in the marks of the result.  If the two are close, the answer is "not certain", never "complete".
The result is a report: nothing is restored, repeated or filled in.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace

LOST = 5.0                      # cost of a missing or an added line
JOIN = 2.0                      # cost of joining two lines (or splitting one)
MARK = 3.0                      # a mark of the source is missing in the pair
KEPT = -1.0                     # a mark is on both sides
SEAMLESS = 4.0                  # lines are joined without any visible seam
CLEAR = 3.0                     # difference that makes an explanation certain
PRESENT = 1.0                   # a joined line leaves at least this much evidence
MAX_STEPS = 300_000

# "RCP-2", "NDE", "I&C": words that usually stay Latin
_LATIN = re.compile(r"(?<![A-Za-z\d&])[A-Z][A-Z\d&]+(?=(?:s)?(?![A-Za-z\d&]))")


@dataclass(frozen=True)
class Line:
    length: int
    marks: Counter = field(default_factory=Counter)
    seams: tuple[float, ...] = ()       # where lines may have been joined, 0..1


@dataclass(frozen=True)
class Verdict:
    certain: bool                       # the numbers below are certain
    lost: tuple[int, ...] = ()          # source lines without a translation
    named: bool = True                  # it is certain which lines they are
    split: bool = False                 # a source line became several


def latin_marks(line: str) -> set[str]:
    """Abbreviations of a line; none if it is written in capitals anyway."""
    letters = [c for c in line if c.isalpha()]
    if sum(c.isupper() for c in letters) > 0.6 * len(letters) and len(letters) > 8:
        return set()
    return set(_LATIN.findall(line))


_SEAM = re.compile(r"[.;:,!?–—/](?=\s)|(?<=[a-zа-яіїєґ\d)])\s+(?=[A-ZА-ЯІЇЄҐ][a-zа-яіїєґ'])"
                   r"|\s(?:and|or|as well as|та|і|й|або|а також)\s")


def seams(line: str) -> tuple[float, ...]:
    return tuple(m.end() / len(line) for m in _SEAM.finditer(line))


def _length_cost(source: int, target: int, ratio: float) -> float:
    return (math.log((target + 8) / (ratio * source + 8)) / 0.3) ** 2


def compare(source: list[Line], target: list[Line], ratio: float = 1.05) -> Verdict:
    """``ratio``: usual length of a translation relative to its source."""
    verdict, cost = _compare(source, target, ratio)
    if not verdict.certain or not verdict.lost or not target:
        return verdict
    if len(verdict.lost) > 5 or len(source) > 60:
        return replace(verdict, named=False)
    # would another line explain it almost as well?
    named = all(_compare(source, target, ratio, keep=i)[1] - cost >= CLEAR / 2 for i in verdict.lost)
    return replace(verdict, named=named)


def _compare(source, target, ratio: float, keep: int = -1) -> tuple[Verdict, float]:
    """The verdict and its cost; line ``keep`` must not be the lost one."""
    n, m = len(source), len(target)
    if not n:
        return Verdict(True), 0.0
    if not m:
        return Verdict(True, tuple(range(n))), 0.0
    widest = max(2, n - m + 1)
    if n * m * widest > MAX_STEPS:
        return Verdict(False), 0.0
    everywhere = sum((x.marks for x in target), Counter())
    at = [0]
    for x in source:
        at.append(at[-1] + x.length)

    def evidence(lines: list[Line], j: int, wide: int = 1) -> float:
        """Do length and marks of these source lines fit target lines j..j+wide?"""
        mine = lines[0].marks if len(lines) == 1 else sum((x.marks for x in lines), Counter())
        theirs = target[j].marks if wide == 1 else target[j].marks + target[j + 1].marks
        cost = _length_cost(sum(x.length for x in lines) + len(lines) - 1,
                            sum(x.length for x in target[j:j + wide]), ratio)
        for mark in mine:
            if mark in theirs:
                cost += KEPT
            else:
                # absent everywhere: perhaps only translated in another way
                cost += MARK if mark in everywhere or not mark.isalpha() else MARK / 3
        return cost

    def pair(i: int, k: int, j: int, wide: int = 1) -> float:
        """Source lines i..i+k are target lines j..j+wide."""
        cost = evidence(source[i:i + k], j, wide) + JOIN * (k - 1 + wide - 1)
        length = target[j].length
        near = 0.12 + 5 / max(1, length)
        for x in range(i + 1, i + k):               # every place where two lines meet
            meet = (at[x] - at[i]) / max(1, at[i + k] - at[i])
            if not any(abs(s - meet) <= near for s in target[j].seams):
                cost += SEAMLESS
        return cost

    def all_there(i: int, k: int, j: int) -> bool:
        """The joined line would fit clearly worse without any one of its lines.
        A heading next to a long paragraph is too short to be missed."""
        lines = source[i:i + k]
        whole = evidence(lines, j)
        return all(evidence(lines[:x] + lines[x + 1:], j) >= whole + PRESENT for x in range(k))

    inf = math.inf
    # best[lost?][i][j]: lines i.. of the source against lines j.. of the target
    tail = [[[inf] * (m + 1) for _ in range(n + 1)] for _ in (0, 1)]
    step: list = [[[None] * (m + 1) for _ in range(n + 1)] for _ in (0, 1)]
    tail[0][n][m] = 0.0
    for i in range(n, -1, -1):
        for j in range(m, -1, -1):
            options: list[tuple] = []           # (cost, with a loss, k, wide, state after)
            if j < m:
                options += [(LOST + tail[s][i][j + 1], s, 0, 1, s) for s in (0, 1)]
                for k in range(1, min(widest, n - i) + 1):
                    if tail[0][i + k][j + 1] < inf or tail[1][i + k][j + 1] < inf:
                        c = pair(i, k, j)
                        options += [(c + tail[s][i + k][j + 1], s, k, 1, s) for s in (0, 1)]
            if j + 1 < m and i < n:
                c = pair(i, 1, j, 2)
                options += [(c + tail[s][i + 1][j + 2], s, 1, 2, s) for s in (0, 1)]
            if i < n and i != keep:
                options += [(LOST + tail[s][i + 1][j], 1, 1, 0, s) for s in (0, 1)]
            for option in options:
                if option[0] < tail[option[1]][i][j]:
                    tail[option[1]][i][j] = option[0]
                    step[option[1]][i][j] = option
    whole, short = tail[0][0][0], tail[1][0][0]
    state = int(short < whole)
    certain = abs(whole - short) >= CLEAR
    lost, split, i, j = [], False, 0, 0
    while (i, j) != (n, m):
        _, _, k, wide, after = step[state][i][j]
        if not wide:
            lost.append(i)
        elif k > 1 and not state:
            certain = certain and all_there(i, k, j)
        split |= wide == 2 or not k
        i, j, state = i + k, j + wide, after
    return Verdict(certain, tuple(lost), split=split), min(whole, short)
