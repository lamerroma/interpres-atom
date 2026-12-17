"""Deterministic fixes applied to model output after translation.

* Decimal separators follow the target language: ``17.6`` in an English
  source becomes ``17,6`` in Ukrainian (and back for UK -> EN), but only for
  numbers that appear in the source as plain decimals.  Dates, versions,
  section/table numbers, codes and standards (``14.03.2025``, ``4.2``,
  ``V.2.6-98``) are left alone.
* Digit-group spaces from the source are kept (``1 250`` must not become
  ``1250``).
* Markdown emphasis is reconciled with the source: emphasis the source did
  not have is removed, and bold the model turned into italic is restored.
"""

from __future__ import annotations

import re

COMMA_DECIMAL_LANGS = {
    "ukrainian", "russian", "german", "french", "polish", "czech", "slovak",
    "bulgarian", "spanish", "italian", "portuguese", "dutch", "romanian",
    "hungarian", "finnish", "swedish", "danish", "turkish", "greek", "indonesian",
}
POINT_DECIMAL_LANGS = {"english", "chinese", "japanese", "korean", "hebrew", "hindi",
                       "thai", "tagalog", "arabic", "persian", "gujarati", "vietnamese"}

# words after which "4.2" is a section/table/figure number, not a decimal
_REF_WORDS = re.compile(
    r"(?:table|section|clause|figure|fig|item|chapter|appendix|annex|sheet|rev|revision|"
    r"version|ver|v|no|p|pp|таблиц\w*|розділ\w*|підрозділ\w*|пункт\w*|п|пп|рис\w*|"
    r"формул\w*|додат\w*|глав\w*|стат\w*|ст|аркуш\w*|редакц\w*|версі\w*|зміна|зміни|№)"
    r"[\s.:№]*$",
    re.I,
)

# a decimal that is not part of a longer dotted/hyphenated code or a word
_DECIMAL = r"(?<![\w.,\-/])({int})([.,])(\d+)(?![\w]|[.,]\d|-\d|/\d)"


def _sep_for(lang: str) -> str | None:
    n = (lang or "").strip().lower()
    if n in COMMA_DECIMAL_LANGS:
        return ","
    if n in POINT_DECIMAL_LANGS:
        return "."
    return None


def _source_decimals(src: str) -> set[tuple[str, str]]:
    """(integer part, fraction) pairs written in the source as decimals."""
    found = set()
    for m in re.finditer(_DECIMAL.format(int=r"\d+"), src):
        before = src[max(0, m.start() - 20):m.start()]
        if _REF_WORDS.search(before):
            continue
        found.add((m.group(1), m.group(3)))
    return found


def fix_decimal_separators(src: str, out: str, lang_to: str) -> str:
    sep = _sep_for(lang_to)
    if not sep or not out:
        return out
    decimals = _source_decimals(src)
    if not decimals:
        return out

    def repl(m):
        if (m.group(1), m.group(3)) not in decimals:
            return m.group(0)
        before = out[max(0, m.start() - 20):m.start()]
        if _REF_WORDS.search(before):
            return m.group(0)
        return f"{m.group(1)}{sep}{m.group(3)}"

    return re.sub(_DECIMAL.format(int=r"\d+"), repl, out)


_GROUPED = re.compile(r"(?<![\d.,])\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?![\d])")


def keep_digit_groups(src: str, out: str) -> str:
    """Restore ``1 250`` style grouping that the model collapsed to ``1250``."""
    for m in _GROUPED.finditer(src):
        grouped = m.group(0)
        plain = re.sub(r"\D", "", grouped)
        out = re.sub(rf"(?<![\d.,]){plain}(?![\d])", grouped, out)
    return out


_EMPH = re.compile(r"(?<![*\w])(\*{1,2})([^*\n]+?)\1(?![*\w])")
_ANY_EMPH = re.compile(r"(?<![*\w])\*{1,2}([^*\n]+?)\*{1,2}(?![*\w])")


def fix_emphasis(src: str, out: str) -> str:
    """Make Markdown emphasis in ``out`` consistent with ``src``."""
    has_bold = bool(re.search(r"(?<![*\w])\*\*[^*\n]+?\*\*(?![*\w])", src))
    has_italic = bool(re.search(r"(?<![*\w])\*[^*\n]+?\*(?![*\w])", src.replace("**", "")))
    if not has_bold and not has_italic:
        return _ANY_EMPH.sub(r"\1", out)
    if has_bold and not has_italic:
        # the model often turns **bold** into *italic*
        return _EMPH.sub(lambda m: f"**{m.group(2)}**", out)
    if has_italic and not has_bold:
        return _EMPH.sub(lambda m: f"*{m.group(2)}*", out)
    return out


def postprocess(src: str, out: str, lang_to: str, markdown: bool = False) -> str:
    if not isinstance(out, str) or not out:
        return out
    out = keep_digit_groups(src, out)
    out = fix_decimal_separators(src, out, lang_to)
    if markdown:
        out = fix_emphasis(src, out)
    return out
