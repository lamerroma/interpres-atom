"""Split plain text into translatable segments and put it back together.

The layout of the source is kept exactly: line breaks, blank lines, tabs
(cells pasted from a spreadsheet) and indentation are never sent to the
model, they are copied from the source.  Only the text between them is
translated.  This is what makes the result independent of how a model
handles new lines (the rinex20 TranslateGemma build stops at "\\n\\n", and
translategemma:12b merges or drops lines).

Two refinements:

* soft line wraps (text copied from PDF, where a line ends mid-sentence and
  the next line starts with a lowercase letter) are joined with a space, so
  the model sees whole sentences;
* a segment longer than ``max_segment`` characters is split at sentence
  ends, then at spaces, so one request never exceeds the output limit.

Segments without letters (numbers, dates, symbols) and lone technical codes
(``TH-01``, ``1RL21AA001``) are not sent to the model at all, and neither are
JSON configurations and fenced code (``literals``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from text_adapter import literals

_LOWER = "a-zа-яіїєґ"
_LETTER = re.compile(r"[^\W\d_]")
# a newline inside a sentence: previous line ends with a letter, digit,
# comma, or closing bracket, and the next line starts with a lowercase letter.
_SOFT_WRAP = re.compile(rf"(?<=[\w,)\]])[ \t]*\n[ \t]*(?=[{_LOWER}])")
# separators copied verbatim: any whitespace run containing a newline or tab
_SEP = re.compile(r"(\s*[\n\t]\s*)")
_SENTENCE_END = re.compile(r"(?<=[.!?…;:])(\s+)(?=[\"'«(\[A-ZА-ЯІЇЄҐ0-9])")
# a single token with a digit and no spaces: a code, not words to translate
_LONE_CODE = re.compile(r"^[\w.\-/:#+°%№()\[\]]*\d[\w.\-/:#+°%№()\[\]]*$")


@dataclass
class Item:
    text: str
    translate: bool


def needs_translation(text: str) -> bool:
    s = text.strip()
    if not s or not _LETTER.search(s):
        return False
    if _LONE_CODE.match(s) or literals.is_config_line(s):
        return False
    return True


def join_soft_wraps(text: str) -> str:
    return _SOFT_WRAP.sub(" ", text)


def _split_long(text: str, max_len: int) -> list[Item]:
    """Split one long segment into pieces of at most ``max_len`` characters."""
    if len(text) <= max_len:
        return [Item(text, True)]
    parts = _SENTENCE_END.split(text)
    sentences, gaps = parts[0::2], parts[1::2]
    # greedy: join sentences while they fit
    items: list[Item] = []
    current = sentences[0]
    for gap, sentence in zip(gaps, sentences[1:]):
        if len(current) + len(gap) + len(sentence) <= max_len:
            current += gap + sentence
        else:
            items.extend(_split_words(current, max_len))
            items.append(Item(gap, False))
            current = sentence
    items.extend(_split_words(current, max_len))
    return items


def _split_words(text: str, max_len: int) -> list[Item]:
    items: list[Item] = []
    while len(text) > max_len:
        cut = text.rfind(" ", max_len // 2, max_len)
        if cut <= 0:
            cut = max_len  # no space: hard cut (very long token)
            items.append(Item(text[:cut], True))
            text = text[cut:]
            continue
        items.append(Item(text[:cut], True))
        items.append(Item(" ", False))
        text = text[cut + 1:]
    if text:
        items.append(Item(text, True))
    return items


def split(text: str, max_segment: int = 1500, soft_wraps: bool = True) -> list[Item]:
    """Items whose concatenation is ``text`` (after soft-wrap joining)."""
    items: list[Item] = []
    pos = 0
    for start, end in literals.block_spans(text):
        items += _split_prose(text[pos:start], max_segment, soft_wraps)
        items.append(Item(text[start:end], False))
        pos = end
    return items + _split_prose(text[pos:], max_segment, soft_wraps)


def _split_prose(text: str, max_segment: int, soft_wraps: bool) -> list[Item]:
    if soft_wraps:
        text = join_soft_wraps(text)
    items: list[Item] = []
    for n, part in enumerate(_SEP.split(text)):
        if n % 2:  # separator
            items.append(Item(part, False))
            continue
        if not part:
            continue
        core = part.strip(" \u00a0")
        lead = part[:len(part) - len(part.lstrip(" \u00a0"))]
        trail = part[len(lead) + len(core):]
        if lead:
            items.append(Item(lead, False))
        if core:
            if needs_translation(core):
                items.extend(_split_long(core, max_segment))
            else:
                items.append(Item(core, False))
        if trail:
            items.append(Item(trail, False))
    return items


def batches(items: list[Item], max_chars: int, max_items: int = 40) -> list[list[int]]:
    """Indices of translatable items grouped into requests."""
    out: list[list[int]] = []
    current: list[int] = []
    size = 0
    for i, item in enumerate(items):
        if not item.translate:
            continue
        n = len(item.text)
        if current and (size + n > max_chars or len(current) >= max_items):
            out.append(current)
            current, size = [], 0
        current.append(i)
        size += n
    if current:
        out.append(current)
    return out


def join(items: list[Item], translated: dict[int, str]) -> str:
    return "".join(translated.get(i, item.text) for i, item in enumerate(items))


def prefix(items: list[Item], translated: dict[int, str], extra: tuple[int, str] | None = None) -> str:
    """The text up to the first item that has no translation yet.

    ``extra`` is an (index, partial text) pair for an item being streamed.
    """
    out = []
    for i, item in enumerate(items):
        if i in translated:
            out.append(translated[i])
        elif not item.translate:
            out.append(item.text)
        elif extra is not None and extra[0] == i:
            out.append(extra[1])
            break
        else:
            break
    return "".join(out).rstrip()
