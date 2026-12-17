"""Terminology glossaries (EN <-> UK) injected into translation prompts.

Glossaries are CSV files with the columns ``en,uk,domain,note``.  Built-in
ones live in ``glossaries/``; an administrator may upload a custom glossary
(CSV or TBX), stored next to the config.  Glossaries hold only terms that a
person entered on purpose, never text from translated documents.

For each piece of text, only the entries whose source term occurs in it are
added to the prompt, longest terms first, so the prompt stays short.
English terms match case-insensitively with a plural ``-s/-es``; Ukrainian
terms match by word stems so that inflected forms are found.
"""

from __future__ import annotations

import csv
import io
import os
import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass

FIELDS = ("en", "uk", "domain", "note")
MAX_TERM_LEN = 200
MAX_ENTRIES = 20000


@dataclass(frozen=True)
class Entry:
    en: str
    uk: str
    domain: str = ""
    note: str = ""


class GlossaryError(ValueError):
    pass


# ── parsing ──────────────────────────────────────────────────────────────────
def parse_csv(data: bytes) -> list[Entry]:
    text = data.decode("utf-8-sig")
    sample = text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        return []
    header = [h.strip().lower() for h in rows[0]]
    if "en" in header and "uk" in header:
        idx = {name: header.index(name) for name in FIELDS if name in header}
        body = rows[1:]
    else:  # no header: en, uk, [domain], [note]
        idx = {name: i for i, name in enumerate(FIELDS)}
        body = rows

    def col(row, name):
        i = idx.get(name)
        return row[i].strip() if i is not None and i < len(row) else ""

    return _validated(Entry(col(r, "en"), col(r, "uk"), col(r, "domain"), col(r, "note"))
                      for r in body)


def parse_tbx(data: bytes) -> list[Entry]:
    """Read EN/UK term pairs from TBX (TermBase eXchange) XML."""
    head = data[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in head:
        raise GlossaryError("TBX з DOCTYPE/ENTITY не приймається")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise GlossaryError(f"Некоректний TBX: {e}") from e

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    def lang_of(el):
        for k, v in el.attrib.items():
            if local(k) == "lang":
                return v.lower().split("-")[0]
        return ""

    entries = []
    for entry in root.iter():
        if local(entry.tag) not in ("termEntry", "conceptEntry"):
            continue
        terms: dict[str, str] = {}
        domain = ""
        for el in entry.iter():
            name = local(el.tag)
            if name in ("langSet", "langSec"):
                lang = lang_of(el)
                for t in el.iter():
                    if local(t.tag) == "term" and (t.text or "").strip():
                        terms.setdefault(lang, t.text.strip())
                        break
            elif name == "descrip" and el.attrib.get("type") == "subjectField":
                domain = (el.text or "").strip()
        if "en" in terms and "uk" in terms:
            entries.append(Entry(terms["en"], terms["uk"], domain, ""))
    return _validated(entries)


def parse_file(filename: str, data: bytes) -> list[Entry]:
    name = filename.lower()
    if name.endswith((".tbx", ".xml")):
        return parse_tbx(data)
    if name.endswith((".csv", ".tsv", ".txt")):
        return parse_csv(data)
    raise GlossaryError("Підтримуються файли CSV або TBX")


def to_csv(entries) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(FIELDS)
    for e in entries:
        w.writerow([e.en, e.uk, e.domain, e.note])
    return out.getvalue().encode("utf-8")


def _validated(entries) -> list[Entry]:
    out = []
    for e in entries:
        if not e.en or not e.uk:
            continue
        if len(e.en) > MAX_TERM_LEN or len(e.uk) > MAX_TERM_LEN:
            continue
        out.append(e)
        if len(out) > MAX_ENTRIES:
            raise GlossaryError(f"Забагато записів (максимум {MAX_ENTRIES})")
    return out


# ── matching ─────────────────────────────────────────────────────────────────
def _en_pattern(term: str) -> re.Pattern:
    words = re.split(r"[\s\-]+", term.strip())
    parts = [re.escape(w) for w in words]
    parts[-1] += r"(?:s|es)?"
    return re.compile(r"(?<!\w)" + r"[\s\-]+".join(parts) + r"(?!\w)", re.I)


def _uk_stem(word: str) -> str:
    if len(word) <= 4:
        return re.escape(word) + r"\w{0,3}"
    return re.escape(word[:max(4, len(word) - 2)]) + r"\w*"


def _uk_pattern(term: str) -> re.Pattern:
    words = re.split(r"[\s\-]+", term.strip())
    return re.compile(r"(?<!\w)" + r"[\s\-]+".join(_uk_stem(w) for w in words) + r"(?!\w)",
                      re.I)


class Glossary:
    def __init__(self, entries=()):
        self._lock = threading.Lock()
        self._set(list(entries))

    def _set(self, entries):
        seen, forward, backward = set(), [], []
        for e in entries:
            key = e.en.lower()
            if key in seen:
                continue
            seen.add(key)
            forward.append((e, _en_pattern(e.en)))
            backward.append((e, _uk_pattern(e.uk)))
        forward.sort(key=lambda p: -len(p[0].en))
        backward.sort(key=lambda p: -len(p[0].uk))
        with self._lock:
            self.entries = [e for e, _ in forward]
            self._forward, self._backward = forward, backward

    def replace(self, entries):
        self._set(list(entries))

    def __len__(self):
        return len(self.entries)

    def find(self, text: str, lang_from: str, lang_to: str, limit: int = 40):
        """Entries whose source term occurs in ``text`` as (source, target, note)."""
        src, tgt = _lang(lang_from), _lang(lang_to)
        if tgt == "uk" and src in ("en", "auto"):
            pairs, reverse = self._forward, False
        elif tgt == "en" and src in ("uk", "auto"):
            pairs, reverse = self._backward, True
        else:
            return []
        found, taken = [], []
        for entry, pattern in pairs:
            m = pattern.search(text)
            if not m:
                continue
            span = m.span()
            if any(a <= span[0] and span[1] <= b for a, b in taken):
                continue  # part of a longer term already found
            taken.append(span)
            source, target = (entry.uk, entry.en) if reverse else (entry.en, entry.uk)
            found.append((source, target, entry.note))
            if len(found) >= limit:
                break
        return found


def _lang(name: str) -> str:
    n = (name or "").strip().lower()
    return {"english": "en", "ukrainian": "uk", "auto": "auto", "en": "en", "uk": "uk"}.get(n, n)


def prompt_hint(matches, lang_to: str) -> str:
    """Instruction block listing the terms to use; empty if nothing matched."""
    if not matches:
        return ""
    lines = [f"Use this terminology in the {lang_to} translation "
             "(inflect the terms to fit the grammar of each sentence):"]
    for source, target, note in matches:
        # notes describe the Ukrainian term, so they only help EN -> UK
        show_note = note and _lang(lang_to) == "uk"
        lines.append(f"- {source} = {target}" + (f" ({note})" if show_note else ""))
    return "\n".join(lines) + "\n\n"


def load_dir(path: str) -> list[Entry]:
    entries = []
    if not os.path.isdir(path):
        return entries
    for name in sorted(os.listdir(path)):
        if name.lower().endswith(".csv"):
            with open(os.path.join(path, name), "rb") as fh:
                entries.extend(parse_csv(fh.read()))
    return entries
