"""Spelling of numbers in the finished translation.  Values never change.

``SOURCE`` (default): every number is written as in the source text.
``TARGET``: quantities get the marks of the target language ("10,000 h" →
"10 000 год", "12.5 MPa" → "12,5 МПа").

``localize`` needs a reason to touch a number: a unit, digit groups, a
leading zero, an operator or a word such as "factor" before it.  Section and
version numbers, standards, equipment codes, addresses, dates and formulas
have none or are excluded explicitly; in doubt the number stays as written.
"""

from __future__ import annotations

import re
from typing import Optional

from text_adapter import checks, locales, quantities

SOURCE, TARGET = "source", "target"

_SP = quantities.SPACE_CLASS
# words before a number that is a name, not a quantity
_REFERENCE = (
    r"sections?|sect?\.|clauses?|cl\.|chapters?|ch\.|paragraphs?|paras?\.?|items?|steps?|"
    r"tables?|tab\.|figures?|figs?\.|appendix|appendices|annex(?:es)?|pages?|pp?\.|parts?|"
    r"equations?|eqs?\.|version|ver\.?|v\.?|revision|rev\.?|release|build|firmware|software|"
    r"rooms?|valves?|pumps?|tags?|units?|positions?|pos\.|cabinets?|drawings?|nos?\.?|"
    r"розділ\w*|розд\.|підрозділ\w*|глав\w+|пункт\w*|підпункт\w*|пп?\.|таблиц\w*|табл\.|"
    r"рисун\w+|рис\.|додат\w+|сторін\w+|стор\.|частин\w*|формул\w*|верс\w+|вер\.|ревізі\w+|"
    r"ред\.|редакці\w+|реліз\w*|приміщен\w+|арматур\w*|насос\w*|позиці\w+|поз\.|крок\w*|№|§"
)
_DESIGNATION = (r"DN|PN|ND|NPS|ISO|IEC|IEEE|EN|DIN|ASME|ASTM|ANSI|API|RFC|TLS|SSL|HTTP|USB|"
                r"NUREG|IAEA|SSR|SSG|GSR|IP|ДСТУ|ДБН|ДСН|ГОСТ|ОСТ|НП|НАПБ|СОУ|ТУ|СП|ДУ|РУ")
# "Sections 4.2, 4.3 and |5.1": one alternative per character, so that a long
# list cannot make the search slow
_LIST = (r"(?:[\s\d.,;:#/()\"«»&\-–—]|(?<!\w)(?:nos?\.|№|and|or|to|through|і|й|та|або|до)(?!\w))*")
_REFERRED = re.compile(rf"(?<!\w)(?i:{_REFERENCE}){_LIST}$")
_DESIGNATED = re.compile(rf"(?<!\w)(?:{_DESIGNATION}){_LIST}$")
_VALUE_WORD = re.compile(
    r"(?:[=≈<>≤≥~±×]\s?[-−+]?|(?<!\w)(?i:factor|coefficient|ratio|value|index|margin|limit|"
    r"about|approximately|around|equals?|below|above|exceeds?|than|"
    r"коефіцієнт\w*|значенн\w+|показник\w*|індекс\w*|запас\w*|меж\w+|близько|приблизно|"
    r"дорівню\w+|становит\w*|ніж|понад|нижче|вище)(?:\s(?:of|is|at|від|до))?\s[-−+±]?)$")
_POWER_NEXT = re.compile(rf"{_SP}?[×x·*]{_SP}?10(?:\^|[⁻⁰¹²³⁴⁵⁶⁷⁸⁹])")
_LONE_ABBR = re.compile(r"(?<![\w])[A-ZА-ЯІЇЄҐ]{2,}[A-ZА-ЯІЇЄҐ0-9\-]*\s$")
_CODE_TOKEN = re.compile(r"://|\\|@|`|_|--|\{|\}")


def _token(text: str, start: int, end: int) -> str:
    """The run of non-space characters around a number."""
    a = max(text.rfind(c, 0, start) for c in " \n\t\u00a0") + 1
    ends = [i for i in (text.find(c, end) for c in " \n\t\u00a0") if i >= 0]
    return text[a:min(ends)] if ends else text[a:]


def _is_named(text: str, start: int, end: int) -> bool:
    """The number is a part of a name, code, address, version or formula."""
    before = text[max(0, start - 60):start]
    if quantities._IN_CODE.search(before) or _DESIGNATED.search(before):
        return True
    # "pump 12.5 MPa" is a value, "clause 4.2 A" is not
    unit = quantities._UNIT.match(text, end)
    if _REFERRED.search(before) and not (unit and (len(unit["u"]) > 1 or unit["u"] in "%°‰")):
        return True
    after = text[end:end + 12]
    if re.match(r"[-/:_][A-Za-zА-Яа-яІіЇїЄєҐґ]", after) and not (
            quantities.hyphen_unit(text, end) or re.match(r"-[a-zа-яіїєґ]{3,}", after)):
        return True
    if re.match(r"\w", after) and not unit:
        return True
    token = _token(text, start, end)
    if _CODE_TOKEN.search(token):
        return True
    return bool(re.match(r"[\w.\-]{4,}=", token))            # timeout=0.5


def _is_quantity(text: str, q: quantities.Quantity, number: str) -> bool:
    if _is_named(text, q.start, q.end):
        return False
    if q.unit or q.shared or _POWER_NEXT.match(text, q.end):
        return True
    if _LONE_ABBR.search(text, 0, q.start):
        return False
    grouped = bool(quantities._SPACES.search(number)) or len(re.findall(r"[.,]", number)) > 1
    if grouped or number.startswith("0"):
        return True
    if "," in number and "." not in q.key and "?" not in q.key:
        return True                                          # 10,000 read as 10000
    return bool(_VALUE_WORD.search(text, 0, q.start))


def _render(number: str, value: str, fmt: locales.NumberFormat) -> str:
    whole, _, frac = value.lstrip("-±").partition(".")
    marks = re.sub(r"\d", "", number)
    if len(marks) > (1 if frac else 0):                       # keep digit groups, add none
        whole = f"{int(whole):,}".replace(",", fmt.group)
    return whole + (fmt.decimal + frac if frac else "")


def _read(text: str, lang: str) -> list[quantities.Quantity]:
    return quantities.find(text, style=quantities.comma_style(text, lang),
                           points=quantities.point_style(text, lang))


def as_source(src: str, out: str, lang_from: str = "", lang_to: str = "") -> str:
    """Numbers of ``out`` with an equal value are written as in ``src``.

    Also when the source spelling can be read in two ways: writing it back
    leaves the reading to the reader, as in the source."""
    out = quantities.restore_spelling(src, out, lang_from, lang_to)
    for theirs, mine in checks.compare(src, out, lang_from, lang_to).ambiguous:
        theirs, mine = theirs.lstrip("-−–±"), mine.lstrip("-−–±")
        pattern = rf"(?<![\w.,\-/]){re.escape(mine)}(?![\w]|[.,\-/]\w)"
        out = re.sub(pattern, lambda m: theirs, out, count=1)
    return out


def localize(src: str, out: str, lang_from: str = "", lang_to: str = "") -> str:
    """Quantities of ``out`` in the number format of ``lang_to``.

    ``out`` must have the spelling of ``src`` (``as_source``).  A spelling is
    converted only if it is a quantity at every place of the source."""
    fmt = locales.number_format(lang_to)
    if fmt is None:
        return out
    values: dict[str, Optional[str]] = {}
    for q in _read(src, lang_from):
        number = src[q.start:q.end]
        value = q.key.lstrip("-±")
        fine = not value.startswith(("?", "=")) and re.search(r"\D", number) \
            and not q.text.lstrip("-±−–").startswith(".") and _is_quantity(src, q, number)
        if number in values and values[number] != value or not fine:
            values[number] = None
        else:
            values[number] = value
    pieces, pos = [], 0
    for m in quantities.NUM.finditer(out):
        value = values.get(m[0])
        if value is None or _is_named(out, m.start(), m.end()):
            continue
        pieces += [out[pos:m.start()], _render(m[0], value, fmt)]
        pos = m.end()
    return "".join(pieces) + out[pos:]
