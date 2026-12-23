"""Compare the prompts of the text adapter with the TranslateGemma template
on a real model, and show what each stage of the adapter changes.

    python tools/text_prompt_compare.py --ollama http://OLLAMA_HOST:11434 \
        --models rinex20/translategemma3:12b translategemma:12b --out bench-text

Every variant gets the same sentences, model and options (temperature,
num_predict), one request per sentence:

  own             "Translate from English to Ukrainian:" + glossary
  own_plain       the same without the glossary
  template        the TranslateGemma prompt template, no glossary
  template_gloss  the template after the glossary lines
  json            the adapter's JSON request with one value + glossary

The adapter is then run on the same sentences and its stages are scored:
the raw answer, the answer after post-processing, and the final text (after
a second attempt where one was needed).

Scores: lost/changed numbers, units and codes (checks.compare), expectations
of the test set ("must": terms, abbreviations, negations, JSON), chrF where
the set has a reference, and answers with foreign lines.  They only point to
problems; the report lists every output for review by a person.

Without network access to Ollama, ``--replies FILE`` answers from a file
{"model\\nprompt": "answer"}; prompts that are missing there are written to
FILE.missing, to be run elsewhere and added.  Synthetic texts only.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

import glossary as glossary_mod  # noqa: E402
import prompt_bench as pb  # noqa: E402
from text_adapter import (  # noqa: E402
    OllamaChatClient, TextAdapterError, TextTranslator, TranslatorSettings, checks, prompts,
)
from text_adapter.ollama import ChatReply  # noqa: E402

CORPUS = os.path.join(HERE, "..", "tests", "corpus")
SETS = [os.path.join(CORPUS, "testset_text_v2.json"),
        os.path.join(CORPUS, "testset_nuclear_en_uk.json")]
GLOSSARY = glossary_mod.Glossary(glossary_mod.load_dir(os.path.join(HERE, "..", "glossaries")))
SRC, TGT = "English", "Ukrainian"


def hint(text, src=SRC, tgt=TGT):
    return glossary_mod.prompt_hint(GLOSSARY.find(text, src, tgt), tgt)


VARIANTS = {
    "own": lambda s: prompts.single(s, TGT, hint(s), lang_from=SRC),
    "own_plain": lambda s: prompts.single(s, TGT, lang_from=SRC),
    "template": lambda s: pb.prompt_official(s, SRC, TGT),
    "template_gloss": lambda s: hint(s) + pb.prompt_official(s, SRC, TGT),
    "json": lambda s: prompts.batch({"1": s}, TGT, hint(s), lang_from=SRC),
}


class Missing(TextAdapterError):
    code = "missing_reply"


class Recorded:
    """Answers from a file; notes the prompts it does not have."""

    def __init__(self, replies: dict, model: str, missing: list):
        self.replies, self.model, self.missing = replies, model, missing

    def chat(self, prompt, cancel, on_token=None):
        text = self.replies.get(f"{self.model}\n{prompt}")
        if text is None:
            self.missing.append({"model": self.model, "prompt": prompt})
            raise Missing()
        if on_token:
            on_token(text)
        return ChatReply(text, "stop", 0, 0)


def load(paths, limit):
    items = []
    for path in paths:
        found = json.load(open(path, encoding="utf-8"))["items"]
        items += [i for i in found if i.get("src_lang", SRC) == SRC
                  and i.get("tgt_lang", TGT) == TGT][:limit or None]
    return items


def score(item, out) -> dict:
    import re
    issues = checks.compare(item["src"], out, SRC, TGT)
    must = [m for m in item.get("must", []) if not re.search(m, out)]
    must += ["not: " + m for m in item.get("must_not", []) if re.search(m, out)]
    if "terms" in item:
        must += ["|".join(alts) for alts in item["terms"]
                 if not any(re.search(a, out, re.I) for a in alts)]
    return {"out": out, "changes": issues.changes, "missing": issues.missing,
            "extra": issues.extra, "units": issues.units, "failed": must,
            "foreign": out.strip().count("\n") > item["src"].count("\n"),
            "chrf": round(pb.chrf(out, item["ref"]), 1) if item.get("ref") else None}


def adapter(client, item, number_format):
    stages: dict[str, list] = {}
    tr = TextTranslator(client, TranslatorSettings(number_format=number_format),
                        glossary_hint=hint, abbreviations=GLOSSARY.abbreviations,
                        trace=lambda stage, src, text: stages.setdefault(stage, []).append(text))
    event = [e for e in tr.translate(item["src"], SRC, TGT, threading.Event())
             if e.type == "result"][-1]
    return stages, event


def run(args):
    items = load(args.sets, args.limit)
    replies = json.load(open(args.replies, encoding="utf-8")) if args.replies else None
    missing, results = [], []
    for model in args.models:
        client = Recorded(replies, model, missing) if replies is not None else OllamaChatClient(
            args.ollama, model, temperature=args.temperature, read_timeout=args.timeout)
        for item in items:
            if "\n" not in item["src"]:
                for name, build in VARIANTS.items():
                    if args.variants and name not in args.variants:
                        continue
                    try:
                        raw = client.chat(build(item["src"]), threading.Event()).text.strip()
                    except Missing:
                        continue
                    if name == "json":
                        raw = (checks.parse_json_reply(raw) or {}).get("1", "")
                    results.append({"model": model, "id": item["id"], "stage": name,
                                    "src": item["src"], **score(item, raw)})
            try:
                stages, event = adapter(client, item, args.number_format)
            except Missing:
                continue
            rows = [("final", event.text)]
            if "\n" not in item["src"]:
                rows = [(f"adapter_{s}", stages[s][0].strip()) for s in ("raw", "post", "retry_raw")
                        if s in stages] + rows
            for stage, text in rows:
                results.append({"model": model, "id": item["id"], "stage": stage,
                                "src": item["src"], **score(item, text)})
            results[-1]["warnings"] = event.warnings
            print(model, item["id"], file=sys.stderr)
    if missing:
        json.dump(missing, open(args.replies + ".missing", "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print(f"{len(missing)} prompts without an answer: {args.replies}.missing", file=sys.stderr)
    return results


def report(results) -> str:
    lines = ["| Model | Stage | Sentences | Number/code changes | Sentences with failed expectations "
             "| Foreign lines | chrF |", "|---|---|---:|---:|---:|---:|---:|"]
    for key in dict.fromkeys((r["model"], r["stage"]) for r in results):
        rows = [r for r in results if (r["model"], r["stage"]) == key]
        chrf = [r["chrf"] for r in rows if r["chrf"] is not None]
        lines.append(f"| {key[0]} | {key[1]} | {len(rows)} | {sum(r['changes'] for r in rows)} | "
                     f"{sum(bool(r['failed']) for r in rows)} | {sum(r['foreign'] for r in rows)} | "
                     f"{statistics.mean(chrf):.1f} |" if chrf else
                     f"| {key[0]} | {key[1]} | {len(rows)} | {sum(r['changes'] for r in rows)} | "
                     f"{sum(bool(r['failed']) for r in rows)} | {sum(r['foreign'] for r in rows)} | |")
    lines += ["", "## Outputs", ""]
    for key in dict.fromkeys((r["model"], r["id"]) for r in results):
        rows = [r for r in results if (r["model"], r["id"]) == key]
        lines += [f"### {key[0]} {key[1]}", "", f"Source: {rows[0]['src']}", ""]
        for r in rows:
            notes = [f"{n}: {r[n]}" for n in ("missing", "extra", "units", "failed") if r[n]]
            notes += [f"warnings: {r['warnings']}"] if r.get("warnings") else []
            lines.append(f"- **{r['stage']}**: {r['out']}" + (f"  ⚠ {'; '.join(notes)}" if notes else ""))
        lines.append("")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--ollama")
    where.add_argument("--replies", help="JSON file with recorded answers instead of a server")
    ap.add_argument("--models", nargs="+",
                    default=["rinex20/translategemma3:12b", "translategemma:12b"])
    ap.add_argument("--sets", nargs="+", default=SETS)
    ap.add_argument("--variants", nargs="*", choices=sorted(VARIANTS))
    ap.add_argument("--number-format", choices=["source", "target"], default="source")
    ap.add_argument("--temperature", type=float, default=0.1)
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--limit", type=int, default=0, help="sentences per test set")
    ap.add_argument("--out", default="bench-text")
    args = ap.parse_args(argv)
    results = run(args)
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "prompt_compare.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=1)
    text = report(results)
    with open(os.path.join(args.out, "prompt_compare.md"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    print(text.partition("\n\n")[0])


if __name__ == "__main__":
    main()
