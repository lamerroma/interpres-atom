"""Checks and clean-up of model output.

* ``parse_json_reply`` reads the JSON batch answer (code fences tolerated).
* ``clean_reply`` removes chatter seen in the 2026-12-17 benchmark:
  translategemma:12b sometimes starts with "Here's the translation…:" or
  "Ось переклад:" and wraps the answer in ``**…**``.
* ``compare`` finds technical identifiers and numbers of the source that are
  missing from the translation, numbers the model added, and numbers that
  changed order (with multiplicity) (codes such as ``DN 300``,
  ``1RL21AA001``, ``IEC 61508``, ``V.2.6-98``; the benchmark saw "DN 300 /
  PN 16" rewritten as "діаметром 300 мм / 16 бар" and "100 %" dropped).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from text_adapter import quantities

# Latin letters that models swap for look-alike Cyrillic ones (М20 for M20)
_HOMOGLYPHS = str.maketrans("АВЕКМНОРСТХаеорсхІіЈј", "ABEKMHOPCTXaeopcxIiJj")

_NUM = quantities.NUM
# code: a word with a digit and a letter, or with inner . - / _ between digits
_CODE = re.compile(
    r"(?<![\w])(?=[\w.\-/]*\d)(?=[\w.\-/]*[^\W\d_])[\w]+(?:[.\-/:_][\w]+)*(?![\w])"
)
# abbreviation + number: "DN 300", "PN 16", "IEC 61508", "ISO 9001", "ДБН В.2.6"
_ABBR_NUM = re.compile(
    r"(?<![\w])([A-ZА-ЯІЇЄҐ]{2,6})[ \u00a0]((?:[A-ZА-ЯІЇЄҐ]\.)?\d[\w.\-:/]*)"
)
_ABBR_BEFORE = re.compile(r"(?<![\w])[A-ZА-ЯІЇЄҐ]{2,6}[ \u00a0]$")
_SPACES = re.compile(quantities.SPACE_CLASS)

_CHATTER = re.compile(
    r"^\s*(?:"
    r"(?:here(?:'s| is)|below is)\b[^\n]{0,120}?(?:translation|translated)[^\n]{0,120}?:"
    r"|(?:ось|нижче)\b[^\n]{0,80}?переклад[^\n]{0,80}?:"
    r"|(?:translation|переклад)\s*:"
    r")[ \t]*\n*",
    re.IGNORECASE,
)


def _fold(s: str) -> str:
    return _SPACES.sub(" ", s.translate(_HOMOGLYPHS))


def protected_tokens(src: str) -> list[str]:
    """Identifiers and numbers in ``src`` that the translation must keep."""
    found: list[str] = []
    for m in _ABBR_NUM.finditer(src):
        found.append(f"{m.group(1)} {m.group(2)}")
    for m in _CODE.finditer(src):
        found.append(m.group(0))
    for m in _NUM.finditer(src):
        found.append(m.group(0))
    return list(dict.fromkeys(found))


def _has_cyrillic(s: str) -> bool:
    return bool(re.search(r"[а-яіїєґА-ЯІЇЄҐ]", s))


def _identifiers(src: str) -> list[str]:
    """Codes and abbreviation+number pairs, one entry per occurrence.

    Codes with Cyrillic letters are left to the number check: an English
    translation may transliterate them (ДБН В.2.6 -> DBN V.2.6)."""
    out = [f"{m.group(1)} {m.group(2)}" for m in _ABBR_NUM.finditer(src)]
    out += [m.group(0) for m in _CODE.finditer(src)]
    return [t for t in out if not _has_cyrillic(t)]


def _count(haystack: str, needle: str) -> int:
    """Occurrences of ``needle`` as a whole token (not inside a longer code)."""
    return len(re.findall(rf"(?<![\w.\-/]){re.escape(needle)}(?![\w]|[.\-/]\w)", haystack))


@dataclass
class Issues:
    """Differences in codes and numbers between source and translation."""
    missing: list = field(default_factory=list)   # in source, absent or fewer
    extra: list = field(default_factory=list)     # numbers the model added
    reordered: bool = False                       # same numbers, other order
    units: list = field(default_factory=list)     # same number, other or no unit
    # same spelling, but another value by the rules of the other language; not
    # counted: the translation is as intended, a retry could not improve it
    notation: list = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.missing) + len(self.extra) + len(self.units)

    def __bool__(self) -> bool:
        return bool(self.missing or self.extra or self.reordered or self.units
                    or self.notation)


def compare(src: str, out: str, lang_from: str = "", lang_to: str = "") -> Issues:
    """Compare codes and numbers of ``src`` and ``out`` with multiplicity.

    * every identifier must occur in ``out`` at least as often as in ``src``
      (look-alike Cyrillic/Latin letters and kinds of space are ignored);
    * numbers are compared as multisets of values ("17,6" == "17.6",
      "1 250" == "1250"; rules in ``quantities``): missing and added numbers
      are reported, also a changed sign, precision or thousands/decimal mark;
    * a number that kept its value but lost its unit or got another one is in
      ``units`` ("12.5 MPa" == "12,5 МПа", but not "12.5 kPa" or "12.5");
    * a unit without a number, as in the heading "Flow, m3/h", may be spelled
      in the other language ("м³/год"); another or a lost one is ``missing``;
    * a number that kept its spelling but reads as another value in the other
      language is in ``notation`` ("1,234" from English to Ukrainian);
    * if the numbers are the same but come in another order, ``reordered``
      is set (a warning only: word order may change legitimately).
    """
    issues = Issues()
    style_src = quantities.comma_style(src, lang_from)
    style_out = quantities.comma_style(out, lang_to)
    # the number of "DN 300" is part of an identifier and has no unit
    measured = [q for q in quantities.find(src, style=style_src)
                if q.unit or not _ABBR_BEFORE.search(src, 0, q.start)]
    issues.units = quantities.changed_units(measured,
                                            quantities.find(out, style=style_out))
    # units were compared above: "m3/h" is not a technical code
    src, out = quantities.blank_units(src), quantities.blank_units(out)
    src, out = quantities.blank_same_units(src, out)
    f_src, f_out = _fold(src), _fold(out)
    for token, n in Counter(_fold(t) for t in _identifiers(src)).items():
        have = _count(f_out, token)
        if have < n and token.replace(" ", "") != token:
            have += _count(f_out, token.replace(" ", ""))
        if have < n:
            issues.missing.extend([token] * (n - have))
    # digits inside identifiers were checked above: do not count them twice
    n_src, n_out = f_src, f_out
    for token in sorted({_fold(t) for t in _identifiers(src)}, key=len, reverse=True):
        pattern = rf"(?<![\w.\-/]){re.escape(token)}(?![\w]|[.\-/]\w)"
        n_src = re.sub(pattern, " ¦ ", n_src)
        n_out = re.sub(pattern, " ¦ ", n_out)
        if " " in token:
            n_out = re.sub(pattern.replace(re.escape(token), re.escape(token.replace(" ", ""))),
                           " ¦ ", n_out)
    # numbers of a rewritten identifier ("DN 300" -> "діаметром 300") are
    # reported once, as the missing identifier
    for token in issues.missing:
        for d in _NUM.findall(token):
            n_out = re.sub(rf"(?<![\d.,]){re.escape(d)}(?![\d]|[.,]\d)", " ", n_out, count=1)
    q_src = quantities.find(n_src, style=style_src)
    q_out = quantities.find(n_out, style=style_out)
    missing, extra, issues.notation = quantities.difference(q_src, q_out)
    issues.missing.extend(q.text for q in missing)
    issues.extra.extend(q.text for q in extra)
    if not missing and not extra:
        a, b = [q.key for q in q_src], [q.key for q in q_out]
        issues.reordered = sorted(a) == sorted(b) and a != b and len(set(a)) > 1
    return issues


def missing_tokens(src: str, out: str) -> list[str]:
    """Codes and numbers of ``src`` missing from ``out`` (with multiplicity)."""
    return compare(src, out).missing


def clean_reply(src: str, out: str) -> str:
    """Strip chatter and wrapping the source did not have."""
    text = out.strip()
    if not _CHATTER.match(src):
        text = _CHATTER.sub("", text, count=1).strip()
    for fence in ("```",):
        if text.startswith(fence) and text.endswith(fence) and not src.strip().startswith(fence):
            text = text[3:-3].strip()
    s = src.strip()
    if text.startswith("**") and text.endswith("**") and len(text) > 4 \
            and not (s.startswith("**") and s.endswith("**")):
        text = text[2:-2].strip()
    for q_open, q_close in (('"', '"'), ("«", "»"), ("“", "”")):
        if text.startswith(q_open) and text.endswith(q_close) and len(text) > 2 \
                and not s.startswith(q_open) and text.count(q_open) <= 2:
            text = text[1:-1].strip()
    return text


def parse_json_reply(content: str) -> Optional[dict]:
    """``{"1": "..."}`` (or ``[{"id": "1", "t": "..."}]``) as a dict of strings."""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    if not text.startswith(("{", "[")):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return None
        text = text[start:end + 1]
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if isinstance(parsed, list):
        parsed = {str(x["id"]): x.get("t", "") for x in parsed
                  if isinstance(x, dict) and "id" in x}
    if not isinstance(parsed, dict):
        return None
    return {str(k): v for k, v in parsed.items() if isinstance(v, str)}
