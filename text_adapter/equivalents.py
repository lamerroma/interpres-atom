"""Different wordings of one technical fact, for the number check.

``unify`` rewrites powers of ten to one spelling.  ``cancel`` removes facts
that both texts state, whatever the wording:

* voting logic: "3-out-of-4" = "3 out of 4" = "3oo4" = "3 з 4" = "трьох із
  чотирьох" (but not "4 з 3" or "2 з 4");
* calendar quarters: "Q1" = "перший квартал" = "1-й квартал" = "I квартал";
* a number inside a compound word: "3-way" = "триходовий".

A fact is removed only together with an equal one of the other text, so a
lost, changed or repeated value is still there for the checks that follow.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

GAP = " ¦ "

# ── powers of ten ───────────────────────────────────────────────────────────
_SUPER = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_SUPERSCRIPT = re.compile(r"(?<=\d)([⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)")
# "1.2E-05", not a code such as "2E10"
_E_NOTATION = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)[EeЕе]([-−–+]\d{1,3})(?![\w]|[.,\-/]\w)")
_POWER = re.compile(r"10\^\s?\(?([-−–+]?)0*(\d+)\)?")


def unify(text: str) -> str:
    """"10⁻⁵", "10^-05" and "1.2E-5" in one spelling: "1.2×10^-5"."""
    text = _SUPERSCRIPT.sub(lambda m: "^" + m[1].translate(_SUPER), text)
    text = _E_NOTATION.sub(lambda m: f"{m[1]}×10^{m[2]}", text)
    return _POWER.sub(lambda m: "10^" + ("-" if m[1] and m[1] != "+" else "") + m[2], text)


# ── number words ────────────────────────────────────────────────────────────
_WORDS = {
    1: "one один одна одного одному одним однієї", 2: "two два дві двох двом двома",
    3: "three три трьох трьом трьома", 4: "four чотири чотирьох чотирьом чотирма",
    5: "five п'ять п'яти п’ять п’яти", 6: "six шість шести", 7: "seven сім семи",
    8: "eight вісім восьми",
}
_VALUE = {w: n for n, words in _WORDS.items() for w in words.split()}
_COUNT = r"(?:\d{1,2}(?:-?(?:ма|ох|ьох|х|и|а))?|" + "|".join(sorted(_VALUE, key=len, reverse=True)) + ")"
_VOTE = re.compile(
    rf"(?<![\w.,\-/])(?P<a>{_COUNT})"
    r"(?:[ -]out[ -]of[ -](?:the[ -])?|[ -]of[ -](?:the[ -])?|oo"
    r"|(?:[ ][а-яіїєґ']{4,})?[ -](?:з|із|зі)[ -])"
    rf"(?P<b>{_COUNT})(?!\w|[.,]\d)", re.IGNORECASE)

_ORDINAL = {"перш": 1, "друг": 2, "трет": 3, "четверт": 4,
            "first": 1, "second": 2, "third": 3, "fourth": 4}
_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4}
_QUARTER = re.compile(
    r"(?<![\w.\-/])(?:Q(?P<q>[1-4])"
    r"|(?P<o>перш|друг|трет|четверт)[а-яіїєґ]{1,4}[ ]кварта[а-яіїєґ]{1,5}"
    r"|(?P<n>[1-4])(?:-?(?:й|го|му|ий|ого|ому))?[ ](?:кварта[а-яіїєґ]{1,5}|кв\.)"
    r"|(?P<r>[IІ]{1,3}|[IІ]V)[ ](?:кварта[а-яіїєґ]{1,5}|кв\.)"
    r"|(?P<e>first|second|third|fourth)[ ]quarter)(?![\w]|[.\-/]\w)", re.IGNORECASE)
# "breaker Q1", "pump Q2": a tag, not a part of the year
_TAGGED = re.compile(r"\b(?:breaker|switch|transistor|triac|thyristor|valve|pump|relay|motor|"
                     r"contactor|circuit|curve|feeder|cabinet|flow|rate|item|tag|point|"
                     r"вимикач\w*|насос\w*|реле|двигун\w*|витрат\w*|поз\.?)[ ]$", re.IGNORECASE)

_COMPOUND = re.compile(r"(?<![\w.,\-/])(?P<n>[1-8])-(?P<w>[a-zа-яіїєґ]{3,})", re.IGNORECASE)
_PREFIX = {1: "одно", 2: "двох|дво", 3: "трьох|три", 4: "чотирьох|чотири", 5: "п['’]яти",
           6: "шести", 7: "семи", 8: "восьми"}
_STEMS = ("ходов|фазн|петл|петель|канальн|ступен|ступін|стадійн|етапн|контурн|годинн|денн|"
          "добов|тижнев|місячн|річн|поверхов|жильн|полюсн|провідн|рівнев|дюймов|метров|тонн|"
          "сторонн|шаров|блочн|блоков|елемент|опорн|секційн|позиційн|хвилинн")
_IN_WORD = re.compile(
    r"(?<!\w)(?:" + "|".join(f"(?P<u{n}>(?:{p})(?:{_STEMS}))" for n, p in _PREFIX.items())
    + r")\w*|(?<![\w\-])(?P<en>" + "|".join(w.split()[0] for w in _WORDS.values())
    + r")-[a-z]{3,}", re.IGNORECASE)


@dataclass(frozen=True)
class Fact:
    key: str
    text: str
    start: int
    end: int


def _count(word: str) -> int:
    digits = re.match(r"\d+", word)
    return int(digits[0]) if digits else _VALUE[word.lower()]


def _votes(text: str) -> list[Fact]:
    return [Fact(f"{_count(m['a'])}/{_count(m['b'])}", m[0], m.start(), m.end())
            for m in _VOTE.finditer(text)]


def _quarters(text: str) -> list[Fact]:
    found = []
    for m in _QUARTER.finditer(text):
        if m["q"]:
            if m[0][0] != "Q" or _TAGGED.search(text, 0, m.start()):
                continue
            n = int(m["q"])
        elif m["r"]:
            n = _ROMAN[m["r"].upper().replace("І", "I")]
        else:
            n = int(m["n"] or _ORDINAL[(m["o"] or m["e"]).lower()])
        found.append(Fact(f"Q{n}", m[0], m.start(), m.end()))
    return found


def _with_gloss(text: str, facts: list[Fact]) -> list[Fact]:
    """"перший квартал (Q1)" states one fact, not two."""
    out: list[Fact] = []
    for f in facts:
        last = out[-1] if out else None
        if last and last.key == f.key and text[last.end:f.start] == " (" \
                and text[f.end:f.end + 1] == ")":
            out[-1] = Fact(last.key, text[last.start:f.end + 1], last.start, f.end + 1)
        else:
            out.append(f)
    return out


def _blank(text: str, facts: list[Fact]) -> str:
    for f in sorted(facts, key=lambda f: -f.start):
        text = text[:f.start] + GAP + text[f.end:]
    return text


def _pair(a: list[Fact], b: list[Fact]) -> tuple[list, list, list, list]:
    """(equal of a, equal of b, rest of a, rest of b)."""
    common = Counter(f.key for f in a) & Counter(f.key for f in b)
    result = []
    for facts in (a, b):
        left, same, rest = Counter(common), [], []
        for f in facts:
            left[f.key] -= 1
            (same if left[f.key] >= 0 else rest).append(f)
        result.append((same, rest))
    return result[0][0], result[1][0], result[0][1], result[1][1]


def _digits(text: str) -> Counter:
    return Counter(re.findall(r"(?<![\w.,])\d(?![\w]|[.,]\d)", text))


def cancel(src: str, out: str) -> tuple[str, str, list[str], list[str]]:
    """(src, out, missing, extra): the texts without the facts they share.

    ``missing`` and ``extra`` are facts of one kind that both texts state
    with different values ("3-out-of-4" → "4 з 3")."""
    missing: list[str] = []
    extra: list[str] = []
    for find in (_votes, _quarters):
        same_a, same_b, rest_a, rest_b = _pair(_with_gloss(src, find(src)),
                                               _with_gloss(out, find(out)))
        if rest_a and rest_b:
            missing += [f.text for f in rest_a]
            extra += [f.text for f in rest_b]
            same_a, same_b = same_a + rest_a, same_b + rest_b
        src, out = _blank(src, same_a), _blank(out, same_b)
    src, out = _compounds(src, out)
    out, src = _compounds(out, src)
    return src, out, missing, extra


def _compounds(a: str, b: str) -> tuple[str, str]:
    """Drop "3-way" of ``a`` with "триходовий" of ``b`` if ``b`` has no digit."""
    lacking = _digits(a) - _digits(b)
    if not lacking:
        return a, b
    words: dict[str, list[Fact]] = {}
    for m in _IN_WORD.finditer(b):
        n = _VALUE[m["en"].lower()] if m["en"] else int(m.lastgroup[1:])
        words.setdefault(str(n), []).append(Fact(str(n), m[0], m.start(), m.end()))
    gone_a, gone_b = [], []
    for m in _COMPOUND.finditer(a):
        n = m["n"]
        if lacking[n] > 0 and words.get(n):
            lacking[n] -= 1
            gone_a.append(Fact(n, m[0], m.start(), m.end()))
            gone_b.append(words[n].pop(0))
    return _blank(a, gone_a), _blank(b, gone_b)
