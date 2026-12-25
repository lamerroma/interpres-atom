"""Numbers and units as values, for comparing a source with its translation.

Two spellings of one value are equal ("1 234" = "1234", "12.5" = "12,5",
"12.5 MPa" = "12,5 МПа"); everything that changes the value, its sign, its
precision or its unit is a difference.  ``restore_spelling`` writes equal
values as in the source, all other functions only compare.

Rules for separators:

* a space (any kind) between groups of three digits is a thousands separator;
* with both marks present the last one is decimal ("1,234.5", "1.234,5");
* a point is decimal ("1.234" is never 1234); several points are a date,
  clause or version and are compared literally;
* a comma is decimal unless it looks like a thousands group ("1,234").  Then
  the language decides (English -> thousands, other known languages ->
  decimal) and, without a known language, the other numbers of the same text
  ("12.5" -> thousands, "15,7" -> decimal).  If the two contradict each other
  or say nothing, the number is ambiguous and never equals another value.

The same spelling is not always the same number: "1,234 MPa" is 1234 in an
English text and 1.234 in a Ukrainian one.  Documents keep the spelling of
the source, so such numbers are listed separately (``Notation``) for the
reader to check.

A unit that disappears, appears or changes is a difference too.  Units
written in words count ("12 мегапаскалів"), and so does the common unit of a
range ("5-10 MPa").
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
    "ms": "ms мс", "s": "s с sec сек", "min": "min хв", "h": "h год hr hrs",
    "W": "W Вт", "kW": "kW кВт", "MW": "MW МВт", "GW": "GW ГВт",
    "Wh": "Wh Вт·год", "kWh": "kWh кВт·год", "MWh": "MWh МВт·год", "GWh": "GWh ГВт·год",
    "J": "J Дж", "kJ": "kJ кДж", "MJ": "MJ МДж",
    "V": "V В", "kV": "kV кВ", "mV": "mV мВ", "A": "A А", "kA": "kA кА", "mA": "mA мА",
    "Hz": "Hz Гц", "kHz": "kHz кГц", "MHz": "MHz МГц", "GHz": "GHz ГГц",
    "N": "N Н", "kN": "kN кН", "MN": "MN МН", "ohm": "Ω Ом", "K": "K К",
    "Sv": "Sv Зв", "mSv": "mSv мЗв", "uSv": "µSv μSv мкЗв", "Gy": "Gy Гр", "mGy": "mGy мГр",
    "Bq": "Bq Бк", "kBq": "kBq кБк", "MBq": "MBq МБк", "GBq": "GBq ГБк",
    "°C": "°C °С ℃", "°F": "°F", "°": "°", "%": "%", "‰": "‰", "rpm": "rpm об/хв",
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


# ── units in words ──────────────────────────────────────────────────────────
_PREFIX = {"": "", "kilo": "k", "mega": "M", "giga": "G", "hecto": "h", "milli": "m",
           "micro": "u", "centi": "c", "deci": "d", "nano": "n",
           "кіло": "k", "мега": "M", "гіга": "G", "гекто": "h", "мілі": "m",
           "мікро": "u", "санти": "c", "деци": "d", "нано": "n"}
_STEMS = {"pascal": "Pa", "watt": "W", "volt": "V", "ampere": "A", "amp": "A", "hertz": "Hz",
          "newton": "N", "joule": "J", "sievert": "Sv", "gray": "Gy", "becquerel": "Bq",
          "meter": "m", "metre": "m", "gram": "g", "liter": "l", "litre": "l", "second": "s",
          "bar": "bar", "ohm": "ohm", "tonne": "t", "ton": "t", "hour": "h", "minute": "min",
          "percent": "%", "per cent": "%", "atmosphere": "atm",
          "паскал": "Pa", "ват": "W", "вольт": "V", "ампер": "A", "герц": "Hz",
          "ньютон": "N", "джоул": "J", "зіверт": "Sv", "гре": "Gy", "бекерел": "Bq",
          "метр": "m", "грам": "g", "літр": "l", "секунд": "s", "бар": "bar", "ом": "ohm",
          "тонн": "t", "годин": "h", "хвилин": "min", "відсот": "%", "процент": "%",
          "атмосфер": "atm"}


def _any(words) -> str:
    return "|".join(sorted(filter(None, words), key=len, reverse=True))


_WORD = (rf"(?:(?P<sq{{0}}>square|квадратн\w+|кв\.)[ ]|(?P<cu{{0}}>cubic|кубічн\w+|куб\.)[ ])?"
         rf"(?:(?P<p{{0}}>{_any(_PREFIX)})?(?P<w{{0}}>{_any(_STEMS)})[a-zа-яіїєґ]{{{{0,6}}}}"
         r"|(?P<m{0}>м))(?![\w])")
# "12 MPa", "12-мегапаскальний", "5-ти метрів", "20 cubic metres per hour"
_IN_WORDS = re.compile(
    rf"(?:{SPACE_CLASS}|-(?:ти|и|х|ма|го|й)?[ -]?)?(?:"
    + _WORD.format(1) + r"(?:[ ](?:per|на|за|в)[ ]" + _WORD.format(2) + r")?"
    r"|(?P<deg>degrees?|градус\w*)(?:[ ](?P<scale>C|F|Celsius|Fahrenheit|Цельсі\w+|Фаренгейт\w*)"
    r"(?!\w))?|(?P<rpm>revolutions per minute|оберт\w* (?:за|на) хвилину))", re.IGNORECASE)


def _unit_in_words(text: str, pos: int) -> Optional[str]:
    m = _IN_WORDS.match(text, pos)
    if m is None:
        return None
    if m["rpm"]:
        return "rpm"
    if m["deg"]:
        scale = (m["scale"] or "").lower()[:1]
        return {"c": "°C", "ц": "°C", "f": "°F", "ф": "°F"}.get(scale, "°")

    def one(n: int) -> Optional[str]:
        if not m[f"w{n}"] and not m[f"m{n}"]:
            return None
        power = "2" if m[f"sq{n}"] else "3" if m[f"cu{n}"] else ""
        if m[f"m{n}"]:
            return "m" + power if power else None      # "5 м" is a symbol, read before
        return _PREFIX[(m[f"p{n}"] or "").lower()] + _STEMS[m[f"w{n}"].lower()] + power
    first, second = one(1), one(2)
    return f"{first}/{second}" if first and second else first


# models mix look-alike letters inside one symbol ("МPa")
_LOOKALIKE = str.maketrans("АВЕКМНОРСТХаеорсхІі", "ABEKMHOPCTXaeopcxIi")
_FOLDED = {s.translate(_LOOKALIKE): canon for s, canon in _UNITS.items()}
_MIXED = re.compile(rf"{SPACE_CLASS}?([^\W\d_]{{2,4}})(?!\w)")


def _mixed_unit(text: str, pos: int) -> Optional[str]:
    m = _MIXED.match(text, pos)
    if m and re.search("[A-Za-z]", m[1]) and re.search("[А-Яа-яІі]", m[1]):
        return _FOLDED.get(m[1].translate(_LOOKALIKE))
    return None


@dataclass(frozen=True)
class Quantity:
    text: str                 # as written, with its sign
    key: str                  # value; "?..." when the spelling is ambiguous
    unit: Optional[str]       # canonical unit if it is a known one
    start: int                # the number itself in the text
    end: int
    unit_end: int             # end of the unit symbol (== end without one)
    shared: Optional[str] = None   # unit of the next number in "5-10 MPa"
    abbreviated: bool = False      # a short word follows that is not a known unit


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
    seen = DECIMAL if commas else THOUSANDS if points else None
    name = (lang or "").strip().lower()
    if name in ("", "auto"):
        expected = DECIMAL if re.search(r"[а-яіїєґ]", text, re.IGNORECASE) else seen
    else:
        expected = THOUSANDS if name in ("en", "english", "англійська") else DECIMAL
    if commas and points or seen and seen != expected:
        return None
    return expected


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


_JOINT = re.compile(r"\s*(?:[-–—÷…,;/xх×*]|\.{2,3}|to|through|and|or|до|і|й|та|або)?"
                    r"\s*(?:[-−–+±]|\+/[-−–])?\s*", re.IGNORECASE)
_SHORT_WORD = re.compile(rf"{SPACE_CLASS}?[^\W\d_]{{1,4}}(?!\w)")


def find(text: str, lang: str = "", style: Optional[str] = "") -> list[Quantity]:
    """Numbers of ``text`` in order, each with its sign and known unit.

    ``style`` is the result of ``comma_style`` if it is known already (None:
    ambiguous)."""
    style = comma_style(text, lang) if style == "" else style
    out: list[Quantity] = []
    matches = list(NUM.finditer(text))
    shared = None
    for i in range(len(matches) - 1, -1, -1):          # a range takes the unit after it
        m = matches[i]
        sign = ""
        s = _SIGN.search(text[max(0, m.start() - 8):m.start()])
        if s:
            sign = "-" if s["w"] or s["s"] in "-−–" else "±"
        u = _UNIT.match(text, m.end())
        unit = _canonical_unit(u["u"]) if u else \
            _unit_in_words(text, m.end()) or _mixed_unit(text, m.end())
        joined = i + 1 < len(matches) and \
            _JOINT.fullmatch(text, m.end(), matches[i + 1].start())
        shared = (unit or shared) if joined else unit
        out.append(Quantity(sign + m.group(0), sign + value_key(m.group(0), style), unit,
                            m.start(), m.end(), u.end() if u else m.end(),
                            None if unit else shared,
                            not unit and bool(_SHORT_WORD.match(text, m.end()))))
    return out[::-1]


# the end of a word or code that the number belongs to: "V." in "V.2.6", "W-"
_IN_CODE = re.compile(r"(?:[^\W\d_][\w.\-/:]*[.\-/:]|[\w.,/])$")


def _by_value(text: str, lang: str) -> dict[str, list]:
    """Matches of the numbers of ``text`` by value, without those in codes."""
    style, out = comma_style(text, lang), {}
    for m in NUM.finditer(text):
        key = value_key(m.group(0), style)
        if key[0] not in "=?" and not _IN_CODE.search(text[max(0, m.start() - 40):m.start()]):
            out.setdefault(key, []).append(m)
    return out


def restore_spelling(src: str, out: str, lang_from: str = "", lang_to: str = "") -> str:
    """Write the numbers of ``out`` as ``src`` writes the same values.

    Only the spelling can change, never a value: ambiguous numbers and parts
    of codes are left alone.  A value that ``src`` spells in several ways is
    restored in order, if it occurs as often in ``out``."""
    theirs = _by_value(src, lang_from)
    edits = []
    for key, found in _by_value(out, lang_to).items() if theirs else ():
        forms = [m.group(0) for m in theirs.get(key, ())]
        if len(set(forms)) == 1:
            forms = forms[:1] * len(found)
        if len(forms) == len(found):
            edits += [(m.start(), m.end(), f) for m, f in zip(found, forms)]
    for start, end, form in sorted(edits, reverse=True):
        out = out[:start] + form + out[end:]
    return out


def changed_unit_name(src: str, out: str) -> Optional[str]:
    """"mm → м" if ``src`` is only a unit, as in a column "Unit", and ``out``
    is only another one.  Single letters and "min" may mean something else."""
    name, new = src.strip(), out.strip()
    a, b = _UNIT.fullmatch(name), _UNIT.fullmatch(new)
    if a is None or b is None or len(name) < 2 or name in ("min", "хв"):
        return None
    return None if _canonical_unit(a["u"]) == _canonical_unit(b["u"]) else f"{name} → {new}"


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


# a unit without a number before it: "Flow, m3/h", "W/(m2·K)"
_BARE_PART = rf"{_ONE}\^?[23²³]?"
_BARE_UNIT = re.compile(rf"(?<![\w°.\-/·⋅*^]){_BARE_PART}(?:[/·⋅*](?:{_BARE_PART}"
                        rf"|\({_BARE_PART}(?:[·⋅*]{_BARE_PART})*\)))*(?![\w°]|[.\-/·⋅*^(]\w)")


def _bare_powers(text: str) -> dict[str, list]:
    """Matches of units with a power that stand without a number, by unit.

    Only lengths, and seconds in a compound ("m/s2"), can have a power here:
    "A2", "K3" and "N2" are names, not units."""
    out: dict[str, list] = {}
    for m in _BARE_UNIT.finditer(text):
        names, powers = [], False
        for part in re.split(r"([/·⋅*()])", m.group()):
            p = _UNIT_PART.match(part)
            if p is None:
                names.append("·" if part in ("⋅", "*") else part)
                continue
            unit = _UNITS[p["n"]]
            if p["p"]:
                powers = True
                if not (unit in ("mm", "cm", "dm", "m", "km") or unit == "s" and part != m.group()):
                    break
            names.append(unit + _POWER.get(p["p"], ""))
        else:
            if powers:
                out.setdefault("".join(names), []).append(m)
    return out


def blank_same_units(src: str, out: str) -> tuple[str, str]:
    """Both texts without the units that stand alone in both ("m3/h" and
    "м³/год"), as many times as they occur in both.  Without this "m3/h" is
    taken for a code that must stay as it is.  A lost unit or another one is
    left in ``src`` and stays a difference."""
    mine, theirs = _bare_powers(src), _bare_powers(out)
    texts = []
    for text, found in ((src, mine), (out, theirs)):
        spans = [m.span() for unit in mine.keys() & theirs.keys()
                 for m in found[unit][:min(len(mine[unit]), len(theirs[unit]))]]
        for start, end in sorted(spans, reverse=True):
            text = text[:start] + "¦" + text[end:]
        texts.append(text)
    return texts[0], texts[1]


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


@dataclass(frozen=True)
class Notation:
    """One spelling that means different values in the two languages."""
    text: str
    source: str               # values as read in the source and in the translation
    result: str

    def __str__(self) -> str:
        return f"{self.text} ({self.source} → {self.result})"


def _readable(key: str) -> str:
    if not key.startswith("?"):
        return key
    return f"{key[1:].replace(',', '')} або {key[1:].replace(',', '.')}"


def difference(src: list[Quantity], out: list[Quantity]) -> tuple[list, list, list]:
    """(missing, extra, notation) as multisets of values.

    Numbers with the same spelling and another value ("1,234" from English to
    Ukrainian) are in ``notation``, not in the first two lists."""
    a, b = _cancel(src, out, lambda q: q.key)
    missing, extra = _cancel(a, b, _spelling)
    read = {_spelling(q): q.key for q in b}
    same = Counter(map(_spelling, a)) - Counter(map(_spelling, missing))
    values = {_spelling(q): q.key for q in a}
    notation = [Notation(t, _readable(values[t]), _readable(read[t])) for t in same.elements()]
    return missing, extra, notation


def _spelling(q: Quantity) -> str:
    return _SPACES.sub(" ", q.text)


def _same_unit(a: Optional[str], b: Optional[str]) -> bool:
    return a == b or "°" in (a, b) and {a, b} <= {"°", "°C", "°F"}


def changed_units(src: list[Quantity], out: list[Quantity]) -> list[str]:
    """Numbers that are there, but whose unit was changed, lost or added:
    "12.5 MPa → kPa", "12 MPa → без одиниці", "12 → MPa"."""
    found = []
    keys = {q.key for q in src}
    spelled = {_spelling(q): q.key for q in src}
    theirs: dict[str, list[Quantity]] = {}
    for q in out:
        key = q.key if q.key in keys else spelled.get(_spelling(q))
        theirs.setdefault(key, []).append(q)
    for key in dict.fromkeys(q.key for q in src):
        mine = [q for q in src if q.key == key]
        have = theirs.get(key, [])
        for same in (lambda a, b: _same_unit(a.unit, b.unit),
                     lambda a, b: _same_unit(a.unit or a.shared, b.unit or b.shared)):
            for a in list(mine):
                b = next((b for b in have if same(a, b)), None)
                if b is not None:
                    mine.remove(a)
                    have.remove(b)
        # a changed unit first, then lost ones, then added ones
        for a in sorted(mine, key=lambda q: not q.unit):
            b = next((b for b in have if a.unit and b.unit), None) or \
                next((b for b in have if bool(a.unit) != bool(b.unit)), None)
            if b is None:
                continue
            have.remove(b)
            if a.unit or not (a.abbreviated or a.shared or b.unit == "h"):
                found.append(f"{a.text} {a.unit or ''}".rstrip()
                             + f" → {b.unit or 'без одиниці'}")
    return found
