"""JSON and code blocks inside a text: copied, never translated.

A JSON object or a fenced code block that stands on its own lines is not sent
to the model at all.  A short JSON object inside a sentence is sent with it,
and ``restore_inline`` puts the original back if the model changed it.
"""

from __future__ import annotations

import json
import re

_FENCE = re.compile(r"^[ \t]*```[^\n`]*\n.*?^[ \t]*```[ \t]*$", re.MULTILINE | re.DOTALL)
_MAX_TRIES = 300       # opening brackets examined per text
_DECODER = json.JSONDecoder()


def _is_config(value) -> bool:
    return isinstance(value, dict) and bool(value) or \
        isinstance(value, list) and any(isinstance(v, dict) and v for v in value)


def json_spans(text: str) -> list[tuple[int, int]]:
    """Valid JSON objects (and lists of them) in ``text``."""
    spans, pos = [], 0
    for _ in range(_MAX_TRIES):
        m = re.compile(r"\{\s*\"|\[\s*\{").search(text, pos)
        if m is None:
            break
        try:
            value, end = _DECODER.raw_decode(text, m.start())
        except (ValueError, RecursionError):
            pos = m.start() + 1
            continue
        if _is_config(value):
            spans.append((m.start(), end))
        pos = end
    return spans


def block_spans(text: str) -> list[tuple[int, int]]:
    """Fenced code, and JSON that has its lines for itself or spans several."""
    spans = [m.span() for m in _FENCE.finditer(text)]
    for start, end in json_spans(text):
        if any(a <= start and end <= b for a, b in spans):
            continue
        before = text[text.rfind("\n", 0, start) + 1:start]
        after = text[end:].partition("\n")[0]
        if "\n" in text[start:end] or not before.strip() and after.strip() in ("", ","):
            spans.append((start, end))
    return sorted(spans)


def is_config_line(line: str) -> bool:
    """One line of an incomplete JSON file: ``"timeout_s": 30,``."""
    s = line.strip().rstrip(",")
    if not re.match(r'"[^"\n]{1,100}"\s*:', s):
        return False
    for closing in ("", "}", "]"):
        try:
            json.loads("{" + s + closing + "}")
            return True
        except (ValueError, RecursionError):
            continue
    return False


def restore_inline(src: str, out: str) -> str:
    """Put the JSON objects of ``src`` in place of their changed copies.

    Only if ``out`` has as many braced parts; otherwise nothing is changed
    and ``lost`` reports them."""
    wanted = [src[a:b] for a, b in json_spans(src)]
    if not wanted or not lost(src, out):
        return out
    found = [m.span() for m in re.finditer(r"\{[^{}\n]*(?:\{[^{}\n]*\}[^{}\n]*)*\}", out)]
    if len(found) != len(wanted):
        return out
    for (a, b), original in reversed(list(zip(found, wanted))):
        out = out[:a] + original + out[b:]
    return out


def lost(src: str, out: str) -> list[str]:
    """JSON objects of ``src`` that are not in ``out`` character by character."""
    return [src[a:b] for a, b in json_spans(src) if src[a:b] not in out]
