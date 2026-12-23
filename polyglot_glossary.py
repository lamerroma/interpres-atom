"""Glossary matching for the experimental ``/polyglot`` page.

Decides which terms go into the prompt and what to report afterwards.  It
never changes a translation.  ``glossary.py`` serves the other engines and is
not affected.

Terms are found in the source text regardless of case, only as whole words,
in the given form, in explicitly listed variants and in common word forms:
English plural and possessive, Ukrainian case endings.  Where terms overlap,
the longest phrase wins; for the same words the order is the user's own
terms, the NPP test list, the shared glossary.

The same search over the translation tells which terms are visible there.  A
term that is not found is only a reason to look: the model may have used a
synonym, a pronoun or a form the search does not know.
"""

from __future__ import annotations

import csv
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache

OWN, NPP, SHARED = "own", "npp", "shared"
_RANK = {OWN: 0, NPP: 1, SHARED: 2}
_ENDINGS = "аеєиіїоуюяьй"
# case endings of Ukrainian nouns and adjectives
_CASES = ("а|у|і|и|о|е|є|я|ю|ї|ь|й|ам|ами|ах|ом|ем|єм|ою|ею|єю|ів|їв|ей|ям|ями|ях|ові|еві|єві|"
          "ий|ій|ого|ому|им|ім|их|ими|ої|ього|ьому|їм|їх|їми|"
          "ія|ії|ію|ією|ієм|іїв|іям|іями|іях|ієві")
_APOSTROPHES = str.maketrans("’ʼ", "''")

NPP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "glossaries", "experimental", "npp_en_uk.csv")


@dataclass(frozen=True)
class Term:
    """``source``/``target`` go into the prompt; variants are only searched."""
    source: str
    target: str
    source_variants: tuple[str, ...] = ()
    target_variants: tuple[str, ...] = ()
    origin: str = OWN

    def reversed(self) -> "Term":
        return Term(self.target, self.source, self.target_variants,
                    self.source_variants, self.origin)


@dataclass
class Found:
    term: Term
    surfaces: list[str] = field(default_factory=list)    # as written in the text


# ── word forms ──────────────────────────────────────────────────────────────
def _en_last(word: str) -> str:
    if re.search(r"[^aeiou]y$", word, re.I):
        body = re.escape(word[:-1]) + r"(?:y|ies)"
    else:
        body = re.escape(word) + r"(?:s|es)?"
    return body + r"(?:'s?)?"


def _uk_word(word: str) -> str:
    if len(word) < 3 or not re.fullmatch(r"[а-щьюяґєії']+", word, re.I) or word.isupper():
        return re.escape(word)                  # abbreviation, code or preposition
    # "перший" -> "перш", "вода" -> "вод", "клапан" stays; then any case ending.
    # "реакторний" is not a case of "реактор", nor "водень" of "вода".
    stem = word
    while stem[-1].lower() in _ENDINGS and len(word) - len(stem) < 2 and len(stem) > 2:
        stem = stem[:-1]
    return re.escape(stem) + rf"(?:{_CASES})?"


@lru_cache(maxsize=65536)
def _pattern(form: str, lang: str) -> tuple[re.Pattern, str]:
    """(pattern, lower-case literal that any match contains)."""
    words = [w for w in re.split(r"[\s\-]+", form.translate(_APOSTROPHES)) if w] or [form]
    if lang == "uk":
        parts = [_uk_word(w) for w in words]
    else:
        parts = [re.escape(w) for w in words]
        if lang == "en":
            parts[-1] = _en_last(words[-1])
    literal = words[0]
    if lang == "uk":
        literal = literal[:2]
    elif lang == "en" and len(words) == 1 and literal[-1:].lower() == "y":
        literal = literal[:-1]
    return (re.compile(r"(?<!\w)" + r"[\s\-]+".join(parts) + r"(?!\w)", re.I),
            literal.lower())


def _spans(text: str, lowered: str, forms, lang: str):
    for form in forms:
        pattern, literal = _pattern(form, lang)
        if literal in lowered:
            yield from (m.span() for m in pattern.finditer(text))


def find(text: str, terms, lang: str, *, target: bool = False) -> list[Found]:
    """Terms visible in ``text``; with ``target`` their translations.

    Longest phrase first, then origin.  In a translation several terms may
    have the same equivalent, so there all of them count."""
    plain = text.translate(_APOSTROPHES)                  # same length
    lowered = plain.lower()
    hits = []
    for order, term in enumerate(terms):
        forms = ((term.target, *term.target_variants) if target
                 else (term.source, *term.source_variants))
        hits += [(start - end, _RANK[term.origin], order, start, end, term)
                 for start, end in set(_spans(plain, lowered, forms, lang))]
    hits.sort(key=lambda h: h[:4])
    taken: set[int] = set()
    exact: set[tuple[int, int]] = set()
    found: dict[int, Found] = {}
    for _, _, order, start, end, term in hits:
        if (start, end) in exact and target:
            pass
        elif any(i in taken for i in range(start, end)):
            continue
        taken.update(range(start, end))
        exact.add((start, end))
        item = found.setdefault(order, Found(term))
        if text[start:end] not in item.surfaces:
            item.surfaces.append(text[start:end])
    # own terms first: the first ones survive if not all fit into the prompt
    return [found[k] for k in sorted(found, key=lambda k: (_RANK[found[k].term.origin], k))]


# ── glossaries ──────────────────────────────────────────────────────────────
def _split(cell) -> tuple[str, ...]:
    return tuple(v.strip() for v in (cell or "").split("|") if v.strip())


def load_npp(path: str = NPP_FILE) -> list[Term]:
    """The NPP test list (EN, UK); not approved by a specialist yet."""
    with open(path, encoding="utf-8", newline="") as fh:
        return [Term(row["en"], row["uk"], _split(row["en_variants"]),
                     _split(row["uk_variants"]), NPP) for row in csv.DictReader(fh)]


def combine(own, npp, shared, lang_from: str, lang_to: str) -> list[Term]:
    """All terms for this direction; ``npp`` and ``shared`` are EN -> UK.
    The same source term is kept once: own, then NPP, then shared.  From
    Ukrainian the shared one comes first: there "перший контур" is "primary
    circuit", not the abbreviation "RCS" of the NPP list."""
    pair = (lang_from, lang_to)
    stock = [*npp, *shared] if pair in (("en", "uk"), ("uk", "en")) else []
    if pair == ("uk", "en"):
        stock = [t.reversed() for t in (*shared, *npp)]
    out: dict[str, Term] = {}
    for term in [*own, *stock]:
        out.setdefault(" ".join(term.source.lower().split()), term)
    return list(out.values())


# ── report ──────────────────────────────────────────────────────────────────
def report(loaded: int, found: list[Found], in_prompt: set, translation: str,
           lang_to: str) -> dict:
    """Five separate counts and the terms a person should look at.
    ``in_prompt`` holds indexes into ``found``."""
    seen = {f.term for f in find(translation, [f.term for f in found], lang_to, target=True)}
    review = [{"source": f.surfaces[0], "target": f.term.target, "in_prompt": i in in_prompt}
              for i, f in enumerate(found) if f.term not in seen]
    return {"loaded": loaded, "found": len(found), "in_prompt": len(in_prompt),
            "detected": len(found) - len(review), "review": review}


_ABBREVIATION = re.compile(r"(?<![\w-])[A-Z][A-Z0-9]*[A-Z][A-Z0-9]*(?=s?(?!\w))")


def missing_abbreviations(source: str, translation: str, found: list[Found]) -> list[str]:
    """Latin abbreviations of the source that are not in the translation,
    except those a glossary term translates."""
    covered = {a for f in found for s in f.surfaces for a in _ABBREVIATION.findall(s)}
    kept = set(_ABBREVIATION.findall(translation))
    return [a for a in dict.fromkeys(_ABBREVIATION.findall(source))
            if a not in kept and a not in covered]
