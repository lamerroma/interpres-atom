"""Did a translated text lose content or change a value?

``text_adapter.checks`` lists every difference, also harmless ones ("two
pumps" -> "2 насоси").  This module picks those that cannot be harmless.  A
text with such damage is not used: the document keeps the source text there
and is reported as "partial", never as a finished translation.  Nothing is
corrected, guessed or translated again.

Damage is confirmed if

* a number is gone and another one is there instead ("5.75" -> "6.00");
* a decimal fraction, a quantity with a unit or the number of a list item is
  gone altogether;
* an identifier is gone with its digits ("W-046", "1RL21AA001");
* a unit became another one ("12.5 MPa" -> "12.5 kPa").

Numbers that may be written in words, dates and powers of ten in another form
and identifiers whose digits are still there ("IEC 61508" -> "МЕК 61508") are
left to the reader as a remark.
"""

from __future__ import annotations

import re
from typing import Optional, Union

from polyglot_checks import _plain_numbers, _plain_powers
from text_adapter import checks, quantities

COMPLETE, CHECK, PARTIAL = "complete", "check", "partial"

_NUMBER = re.compile(rf"[-−–±]?(?:{quantities.NUM.pattern})")
_ITEM = re.compile(r"\s*(?:№\s*)?(\d+)[.)](?!\d)")
_IN_WORDS = re.compile(
    r"(?<!\w)(?:"
    r"один|одна|одне|одні|одного|одному|однієї|одній|одну|одним|одних|"
    r"дв(?:а|і|ох|ом|ома|оє)|дв(?:адцят|анадцят|іст|охсот)\w*|три|трьо\w*|трьом\w*|трист\w*|"
    r"чотир\w*|п['’ʼ]ят\w*|шіст\w*|шести\w*|сім|семи|сьома|сім(?:дес|надц|сот)\w*|вісім\w*|восьми\w*|"
    r"дев['’ʼ]ят\w*|десят\w*|одинадцят\w*|сорок\w*|сто|ста|сотн\w*|тисяч\w*|мільйон\w*|мільярд\w*|"
    r"половин\w*|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|(?:thir|four|fif|six|seven|eigh|nine)teen|"
    r"(?:twen|thir|for|fif|six|seven|eigh|nine)ty|hundreds?|thousands?|millions?|billions?|half"
    r")(?!\w)", re.IGNORECASE)
_MAGNITUDE = re.compile(r"(?<!\w)(?:thousand|million|billion|тисяч|мільйон|мільярд|тис\.|млн|млрд)", re.IGNORECASE)
# "24 hours" may become "доба", "100 %" may become "повністю"
_SAID_OTHERWISE = frozenset(("h", "min", "s", "%", "°"))


def damage(source: str, text: str, langs: tuple = ("", "")) -> Optional[str]:
    """What was changed or lost for certain, or None."""
    if not re.search(r"\d", source):
        return None
    found = _proved(source, text, langs)
    if found and _proved(_plain(source), _plain(text), langs):     # not only another notation
        return "; ".join(dict.fromkeys(found))
    return None


def _plain(text: str) -> str:
    return _plain_numbers(_plain_powers(text))


def _value(number: str, style: Optional[str]) -> Union[float, str]:
    sign = number[0] if number[0] in "-−–±" else ""
    key = quantities.value_key(number[len(sign):], style)
    try:
        return -float(key) if sign and sign != "±" else sign + key if sign else float(key)
    except ValueError:
        return sign + key


def _proved(source: str, text: str, langs: tuple) -> list[str]:
    issues = checks.compare(source, text, *langs)
    names = [t for t in issues.missing if not _NUMBER.fullmatch(t)]
    out = [f"немає {t}" for t in names if _name_lost(t, text)]
    out += [u for u in issues.units if _other_unit(u)]

    style = quantities.comma_style(text, langs[1])
    extra = [(t, _value(t, style)) for t in issues.extra]
    style, missing = quantities.comma_style(source, langs[0]), []
    for t in issues.missing:
        if t in names:
            continue
        same = next((x for x in extra if x[1] == _value(t, style)), None)   # "3.0" and "3"
        if same is not None:
            extra.remove(same)
        elif not (re.fullmatch(r"\d+", t) and
                  (_IN_WORDS.search(text) or _MAGNITUDE.search(source))):
            missing.append(t)
    if missing and extra:
        out.append(f"{', '.join(missing)} → {', '.join(t for t, _ in extra)}")
    elif missing:
        units = {q.text: q.unit or q.shared for q in quantities.find(source, langs[0])}
        item = _ITEM.match(source)
        out += [f"немає {t}" for t in missing
                if re.search(r"[.,]\d", t) or re.fullmatch(r"0\d+", t) or item and item[1] == t
                or units.get(t) and units[t] not in _SAID_OTHERWISE]
    return out


def _name_lost(name: str, text: str) -> bool:
    digits = re.findall(r"\d+", name)
    if not set(digits) - set(re.findall(r"\d+", text)):
        return False
    if re.fullmatch(r"\d{1,2}-?[A-Za-z]+", name) or not re.search(r"[A-ZА-ЯІЇЄҐ]", name):
        return False                                     # "3-way", "2nd"
    return len("".join(digits)) >= 3 or bool(re.search(r"[.\-/:_]", name))


def _other_unit(change: str) -> bool:
    """"12.5 MPa → kPa", but not "12.5 MPa → без одиниці" or "12 → MPa"."""
    before, _, after = change.partition(" → ")
    return after != "без одиниці" and not re.search(r"\d$", before)


# ── remarks ─────────────────────────────────────────────────────────────────
_WORD = re.compile(r"[^\W\d_]{3,}")


def _cyrillic(lang: str) -> bool:
    return lang.strip().lower() in ("ukrainian", "russian", "bulgarian", "serbian", "macedonian", "belarusian")


def untranslated(source: str, text: str, lang_to: str) -> bool:
    """The source came back as it was.  DocuTranslate does that for a whole
    chunk when the continuation of a cut answer cannot be read, and does not
    count it as an error."""
    if source.split() != text.split():
        return False
    words = [w for w in _WORD.findall(source) if w.islower()]
    foreign = [w for w in words if bool(re.match("[а-яіїєґ]", w)) != _cyrillic(lang_to)]
    return len(words) >= 3 and len(foreign) == len(words)


def much_shorter(source: str, text: str) -> bool:
    return len(source) >= 80 and len(text) < 0.45 * len(source)


def quote(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return f"«{text[:limit]}{'…' if len(text) > limit else ''}»"
