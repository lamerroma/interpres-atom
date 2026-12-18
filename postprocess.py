"""Deterministic fixes applied to model output after translation.

* Numbers are written exactly as in the source: the model must not change
  ``17.6`` to ``17,6`` or ``1 234`` to ``1234`` (decision of the project
  owner, 2026-12-17).  Dates, codes and standards are never touched.
* Markdown emphasis is reconciled with the source: emphasis the source did
  not have is removed, and bold the model turned into italic is restored.
"""

from __future__ import annotations

import re

_SPACES = "[ \u00a0\u202f]"
# a number: optional digit groups separated by spaces, optional fraction.
# Not part of a dotted/hyphenated code, date or word (14.03.2025, V.2.6-98).
_NUMBER = re.compile(
    rf"(?<![\w.,\-/])(\d{{1,3}}(?:{_SPACES}\d{{3}})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?![\w]|[.,]\d|-\d|/\d)"
)


def _key(number: str) -> str:
    """Value of a number regardless of grouping spaces and decimal mark."""
    return re.sub(_SPACES, "", number).replace(",", ".")


def restore_numbers(src: str, out: str) -> str:
    """Write every number exactly as in the source.

    If the model changed ``17.6`` to ``17,6`` or ``1 234`` to ``1234``, the
    source spelling is put back.  Numbers the source writes in two different
    ways are left as the model wrote them.
    """
    forms: dict[str, set[str]] = {}
    for m in _NUMBER.finditer(src):
        forms.setdefault(_key(m.group(1)), set()).add(m.group(1))
    if not forms:
        return out

    def repl(m):
        found = forms.get(_key(m.group(1)))
        if found and len(found) == 1:
            return next(iter(found))
        return m.group(1)

    return _NUMBER.sub(repl, out)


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


def postprocess(src: str, out: str, lang_to: str = "", markdown: bool = False) -> str:
    if not isinstance(out, str) or not out:
        return out
    out = restore_numbers(src, out)
    if markdown:
        out = fix_emphasis(src, out)
    return out
