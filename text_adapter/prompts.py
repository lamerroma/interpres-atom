"""Prompts of the text adapter.

Both are the variants that won the 2026-12-17 benchmark on the lab GPU
(bench/prompt-bench-glossary-2026-12-17.md): "current_gloss" for one segment
and "json_gloss" for several.  The official TranslateGemma prompt used by
TranslateGemma UI scored worse there (it rewrote units and dates) and needs
an explicit source language, so it is not used.
"""

from __future__ import annotations

import json


def single(text: str, lang_to: str, hint: str = "", keep: list[str] | None = None) -> str:
    return hint + _keep_line(keep) + f"Translate to {lang_to}:\n\n{text}"


def batch(segments: dict[str, str], lang_to: str, hint: str = "",
          custom_prompt: str = "") -> str:
    instruction = (
        f"Translate each JSON value into {lang_to}. "
        "Return ONLY a valid JSON object with exactly the same keys and translated values. "
        "Do not add commentary."
    )
    if custom_prompt.strip():
        instruction = f"{custom_prompt.strip()}\n{instruction}"
    return f"{hint}{instruction}\n\n{json.dumps(segments, ensure_ascii=False)}"


def _keep_line(keep: list[str] | None) -> str:
    if not keep:
        return ""
    return ("Copy these codes and numbers exactly as written, do not translate or "
            "convert them: " + ", ".join(keep) + "\n\n")
