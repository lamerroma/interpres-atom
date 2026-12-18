"""Checks and clean-up of model output.

* ``parse_json_reply`` reads the JSON batch answer (code fences tolerated).
* ``clean_reply`` removes chatter seen in the 2026-12-17 benchmark:
  translategemma:12b sometimes starts with "Here's the translation…:" or
  "Ось переклад:" and wraps the answer in ``**…**``.
* ``missing_tokens`` lists technical identifiers and numbers of the source
  that are absent from the translation (codes such as ``DN 300``,
  ``1RL21AA001``, ``IEC 61508``, ``V.2.6-98``; the benchmark saw "DN 300 /
  PN 16" rewritten as "діаметром 300 мм / 16 бар" and "100 %" dropped).
"""

from __future__ import annotations

import json
import re
from typing import Optional

# Latin letters that models swap for look-alike Cyrillic ones (М20 for M20)
_HOMOGLYPHS = str.maketrans("АВЕКМНОРСТХаеорсхІіЈј", "ABEKMHOPCTXaeopcxIiJj")

# a number, with optional thousands groups ("1 250") and decimal part
_NUM = re.compile(r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)*")
# code: a word with a digit and a letter, or with inner . - / _ between digits
_CODE = re.compile(
    r"(?<![\w])(?=[\w.\-/]*\d)(?=[\w.\-/]*[^\W\d_])[\w]+(?:[.\-/:_][\w]+)*(?![\w])"
)
# abbreviation + number: "DN 300", "PN 16", "IEC 61508", "ISO 9001", "ДБН В.2.6"
_ABBR_NUM = re.compile(
    r"(?<![\w])([A-ZА-ЯІЇЄҐ]{2,6})[ \u00a0]((?:[A-ZА-ЯІЇЄҐ]\.)?\d[\w.\-:/]*)"
)
_SPACES = re.compile(r"[ \u00a0\u202f]")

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
    seen, out = set(), []
    for t in found:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _num_key(number: str) -> str:
    """"1 250,5" and "1250.5" are the same number."""
    return _SPACES.sub("", number).replace(",", ".")


def _has_cyrillic(s: str) -> bool:
    return bool(re.search(r"[а-яіїєґА-ЯІЇЄҐ]", s))


def missing_tokens(src: str, out: str) -> list[str]:
    """Protected tokens of ``src`` not found in ``out``.

    Comparison ignores look-alike Cyrillic/Latin letters and the kind of
    space.  A token with Cyrillic letters (``ДБН В.2.6-98``) may be
    transliterated in an English translation, so only its digits part is
    required.  Numbers are compared by value of their digits, so "17,6"
    matches "17.6" (``postprocess.restore_numbers`` fixes the spelling).
    """
    folded = _fold(out)
    digits_out = set(re.findall(r"\d+", out))
    numbers_out = {_num_key(m) for m in _NUM.findall(out)}
    missing = []
    for token in protected_tokens(src):
        t = _fold(token)
        if _NUM.fullmatch(token):
            if _num_key(token) not in numbers_out:
                missing.append(token)
            continue
        if _has_cyrillic(token):
            core = re.findall(r"\d+", token)
            if not all(d in digits_out for d in core):
                missing.append(token)
            continue
        if t not in folded and t.replace(" ", "") not in folded.replace(" ", ""):
            missing.append(token)
    return missing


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
