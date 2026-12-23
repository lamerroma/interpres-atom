"""Prompts of the text adapter.

Both are the variants that won the 2026-12-17 benchmark on the lab GPU
(bench/prompt-bench-glossary-2026-12-17.md): "current_gloss" for one segment
and "json_gloss" for several.  The official TranslateGemma prompt used by
TranslateGemma UI scored worse there (it rewrote units and dates) and needs
an explicit source language, so it is not used.

With "Автовизначення" (``auto``) the prompts are exactly the benchmarked
ones.  When the user picks the source language it is named in the prompt
("Translate from English to Ukrainian:"); this variant is not benchmarked
yet (tools/text_adapter_bench.py runs it with the corpus languages).
"""

from __future__ import annotations

import json


def _source(lang_from: str | None) -> str | None:
    """The source language when the user chose one; None for auto-detect."""
    if not lang_from or lang_from.strip().lower() in ("auto", ""):
        return None
    return lang_from.strip()


def single(text: str, lang_to: str, hint: str = "", lang_from: str | None = None) -> str:
    src = _source(lang_from)
    head = f"Translate from {src} to {lang_to}:" if src else f"Translate to {lang_to}:"
    return hint + f"{head}\n\n{text}"


def batch(segments: dict[str, str], lang_to: str, hint: str = "",
          custom_prompt: str = "", lang_from: str | None = None) -> str:
    src = _source(lang_from)
    into = f"from {src} into {lang_to}" if src else f"into {lang_to}"
    instruction = (
        f"Translate each JSON value {into}. "
        "Return ONLY a valid JSON object with exactly the same keys and translated values. "
        "Do not add commentary."
    )
    if custom_prompt.strip():
        instruction = f"{custom_prompt.strip()}\n{instruction}"
    return f"{hint}{instruction}\n\n{json.dumps(segments, ensure_ascii=False)}"


def retry(text: str, lang_to: str, hint: str = "", keep: list[str] | None = None,
          lang_from: str | None = None) -> str:
    """Second attempt for one segment, as a JSON object with one value.

    The list of codes to keep used to stand alone before a plain prompt, and
    translategemma:12b copied it into the answer as a line of text.  In JSON
    the answer has a place of its own, and the wording says so."""
    note = ("The translation must contain these parts of the source text, each inside the "
            "sentence where the source has it, never as a separate list: "
            + "; ".join(keep) + "\n\n") if keep else ""
    return hint + note + batch({"1": text}, lang_to, lang_from=lang_from)
