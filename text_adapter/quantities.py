"""Numbers and units as values, for comparing a source with its translation.

Two spellings of one value are equal ("1 234" = "1234", "12.5" = "12,5",
"12.5 MPa" = "12,5 МПа"); everything that changes the value, its sign, its
precision or its unit is a difference.  Nothing here rewrites a document.

Rules for separators:

* a space (any kind) between groups of three digits is a thousands separator;
* with both marks present the last one is decimal ("1,234.5", "1.234,5");
* a point is decimal ("1.234" is never 1234); several points are a date,
  clause or version and are compared literally;
* a comma is decimal unless it looks like a thousands group ("1,234").  Then
  other numbers of the same text decide ("12.5" -> thousands, "15,7" ->
  decimal), next the language (English -> thousands, other known languages ->
  decimal).  If that does not settle it, the number is ambiguous and equals
  only the same spelling, so a possible change is reported, not hidden.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional

SPACE_CLASS = "[ \u00a0\u2007\u2009\u202f]"
_SPACES = re.compile(SPACE_CLASS)

NUM = re.compile(rf"\d{{1,3}}(?:{SPACE_CLASS}\d{{3}})+(?!\d)(?:[.,]\d+)?|\d+(?:[.,]\d+)*")
_THOUSANDS_COMMA = re.compile(r"[1-9]\d{0,2}(?:,\d{3})+")
# a sign counts only where it cannot be a hyphen or a range ("W-001", "5-10")
# or a dash between words ("Кількість – 5")
_SIGN = re.compile(rf"(?:(?:^|[\s(\[=<>≤≥~≈:;,/|¦])(?P<s>[-−–]|±|\+/[-−–])"
                   rf"|\b(?P<w>minus|мінус|минус){SPACE_CLASS})$", re.IGNORECASE)
_MINUS_WORD = re.compile(rf"\b(?:minus|мінус|минус){SPACE_CLASS}(?=\d)", re.IGNORECASE)

THOUSANDS, DECIMAL = "thousands", "decimal"

# canonical unit -> spellings (Latin, Ukrainian)
_BASE_UNITS = {
    "Pa": "Pa Па", "hPa": "hPa гПа", "kPa": "kPa кПа", "MPa": "MPa МПа", "GPa": "GPa ГПа",
    "bar": "bar бар", "mbar": "mbar мбар", "atm": "atm атм",
    "nm": "nm нм", "um": "µm μm мкм", "mm": "mm мм", "cm": "cm см", "dm": "dm дм",
    "m": "m м", "km": "km км", "l": "l L л", "ml": "ml mL мл",
    "mg": "mg мг", "ug": "µg μg мкг", "g": "g г", "kg": "kg кг", "t": "t т",
    "ms": "ms мс", "s": "s с", "min": "min хв", "h": "h год",
    "W": "W Вт", "kW": "kW кВт", "MW": "MW МВт", "GW": "GW ГВт",
    "Wh": "Wh Вт·год", "kWh": "kWh кВт·год", "MWh": "MWh МВт·год", "GWh": "GWh ГВт·год",
    "J": "J Дж", "kJ": "kJ кДж", "MJ": "MJ МДж",
    "V": "V В", "kV": "kV кВ", "mV": "mV мВ", "A": "A А", "kA": "kA кА", "mA": "mA мА",
    "Hz": "Hz Гц", "kHz": "kHz кГц", "MHz": "MHz МГц", "GHz": "GHz ГГц",
    "N": "N Н", "kN": "kN кН", "MN": "MN МН", "ohm": "Ω Ом", "K": "K К",
    "Sv": "Sv Зв", "mSv": "mSv мЗв", "uSv": "µSv μSv мкЗв", "Gy": "Gy Гр", "mGy": "mGy мГр",
    "Bq": "Bq Бк", "kBq": "kBq кБк", "MBq": "MBq МБк", "GBq": "GBq ГБк",
    "°C": "°C °С ℃", "°F": "°F", "%": "%", "‰": "‰", "rpm": "rpm об/хв",
}
_UNITS = {s: canon for canon, names in _BASE_UNITS.items() for s in names.split()}
_ONE = "(?:" + "|".join(sorted(map(re.escape, _UNITS), key=len, reverse=True)) + ")"
_POWER = {"²": "2", "³": "3", "2": "2", "3": "3"}
_UNIT = re.compile(rf"{SPACE_CLASS}?(?P<u>{_ONE}\^?[23²³]?(?:[/·⋅*]{_ONE}\^?[23²³]?)*)"
                   r"(?![\w°]|[\-/·⋅*^]\w)")
_UNIT_PART = re.compile(rf"(?P<n>{_ONE})\^?(?P<p>[23²³]?)$")


def _canonical_unit(text: str) -> str:
    if text in _UNITS:
        return _UNITS[text]
    out = []
    for part in re.split(r"([/·⋅*])", text):
        if part in "·⋅*/":
            out.append("/" if part == "/" else "·")
            continue
        m = _UNIT_PART.match(part)
        out.append(_UNITS[m["n"]] + _POWER.get(m["p"], ""))
    # "кВт·год" and similar names that contain a separator themselves
    return {"W·h": "Wh", "kW·h": "kWh", "MW·h": "MWh", "GW·h": "GWh"}.get("".join(out),
                                                                       "".join(out))


@dataclass(frozen=True)
class Quantity:
    text: str                 # as written, with its sign
    key: str                  # value; "?..." when the spelling is ambiguous
    unit: Optional[str]       # canonical unit if it is a known one
    start: int                # the number itself in the text
    end: int
    unit_end: int             # end of the unit (== end without a known unit)


def comma_style(text: str, lang: str = "") -> Optional[str]:
    """What a comma in a number like "1,234" means in ``text``."""
    commas = points = False
    for m in NUM.finditer(text):
        n = m.group(0)
        if "," in n and "." in n:
            if n.rfind(".") > n.rfind(","):
                points = True
            else:
                commas = True
        elif n.count(",") == 1 and not _THOUSANDS_COMMA.fullmatch(n):
            commas = True
        elif n.count(",") > 1 and _THOUSANDS_COMMA.fullmatch(n) or n.count(".") == 1:
            points = True
    if commas != points:
        return DECIMAL if commas else THOUSANDS
    name = (lang or "").strip().lower()
    if name in ("", "auto"):
        return DECIMAL if re.search(r"[а-яіїєґ]", text, re.IGNORECASE) else None
    return THOUSANDS if name in ("en", "english", "англійська") else DECIMAL


def value_key(number: str, style: Optional[str] = None) -> str:
    n = _SPACES.sub("", number)
    commas, points = n.count(","), n.count(".")
    if commas and points:
        dec = "," if n.rfind(",") > n.rfind(".") else "."
        other = "." if dec == "," else ","
        whole, _, frac = n.rpartition(dec)
        if n.count(dec) == 1 and re.fullmatch(rf"\d{{1,3}}(?:{re.escape(other)}\d{{3}})+", whole):
            return whole.replace(other, "") + "." + frac
        return "=" + n
    if points > 1:
        return "=" + n                        # date, clause, version
    if commas > 1:
        return n.replace(",", "") if _THOUSANDS_COMMA.fullmatch(n) else "=" + n
    if commas and _SPACES.search(number) is None and _THOUSANDS_COMMA.fullmatch(n):
        if style is None:
            return "?" + n
        return n.replace(",", "" if style == THOUSANDS else ".")
    return n.replace(",", ".")


def find(text: str, lang: str = "", style: Optional[str] = None) -> list[Quantity]:
    """Numbers of ``text`` in order, each with its sign and known unit."""
    style = style or comma_style(text, lang)
    out = []
    for m in NUM.finditer(text):
        sign = ""
        s = _SIGN.search(text[max(0, m.start() - 8):m.start()])
        if s:
            sign = "-" if s["w"] or s["s"] in "-−–" else "±"
        u = _UNIT.match(text, m.end())
        out.append(Quantity(sign + m.group(0), sign + value_key(m.group(0), style),
                            _canonical_unit(u["u"]) if u else None,
                            m.start(), m.end(), u.end() if u else m.end()))
    return out


def blank_units(text: str) -> str:
    """``text`` without the known units that follow a number, so that "m3/h"
    is not taken for a technical code; "minus 40" becomes "-40"."""
    text = _MINUS_WORD.sub("-", text)
    out, pos = [], 0
    for q in find(text):
        if q.unit_end > q.end:
            out += [text[pos:q.end], " ¦ "]
            pos = q.unit_end
    return "".join(out) + text[pos:]


def _cancel(a: list, b: list, key) -> tuple[list, list]:
    """Drop pairs with equal ``key``; the rest keeps its order."""
    common = Counter(map(key, a)) & Counter(map(key, b))
    rest = []
    for items in (a, b):
        left, keep = Counter(common), []
        for q in items:
            if left[key(q)] > 0:
                left[key(q)] -= 1
            else:
                keep.append(q)
        rest.append(keep)
    return rest[0], rest[1]


def difference(src: list[Quantity], out: list[Quantity]) -> tuple[list, list]:
    """(missing, extra) as multisets of values.  The same spelling is always
    the same number; other spellings are equal if their values are."""
    a, b = _cancel(src, out, lambda q: _SPACES.sub(" ", q.text))
    return _cancel(a, b, lambda q: q.key)


def changed_units(src: list[Quantity], out: list[Quantity]) -> list[str]:
    """"12.5 MPa → 12.5 kPa": the value is there, but with another known unit.

    A unit written in words or unknown here is not judged."""
    found = []
    for key in dict.fromkeys(q.key for q in src):
        want = Counter(q.unit for q in src if q.key == key and q.unit)
        have = Counter(q.unit for q in out if q.key == key and q.unit)
        text = next(q.text for q in src if q.key == key)
        for u, v in zip((want - have).elements(), (have - want).elements()):
            found.append(f"{text} {u} → {v}")
    return found
