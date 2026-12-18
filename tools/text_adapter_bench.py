"""Run the synthetic test corpus through the v2 text adapter (Issue #6).

Compares models (translategemma:12b vs rinex20/translategemma3:12b) with the
same code path the web UI uses, against a local Ollama only:

    python tools/text_adapter_bench.py --ollama http://OLLAMA_HOST:11434 \
        --models translategemma:12b rinex20/translategemma3:12b --out bench-text

Modes per model:
  item     each corpus sentence translated alone (streamed single prompt)
  text     all sentences of one direction pasted as one text, one per line,
           with a blank line every 5 lines and a tab-separated table row:
           checks that the layout comes back exactly and measures the JSON
           batch path.
  long     the "text" input repeated to about 12 000 characters: several
           requests, progress, layout.
  cancel   the long text, stopped after the first partial result: seconds
           until the adapter returns (Ollama generation must stop too).

Metrics: chrF vs reference, numbers kept, glossary terms hit, adapter
warnings (codes or numbers missing), exact layout, time, tokens.
Synthetic data only; the report contains the outputs for expert review.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

import glossary as glossary_mod  # noqa: E402
import prompt_bench as pb  # noqa: E402
from text_adapter import (  # noqa: E402
    Cancelled, OllamaChatClient, TextAdapterError, TextTranslator, TranslatorSettings,
)

GLOSSARY = glossary_mod.Glossary(glossary_mod.load_dir(os.path.join(HERE, "..", "glossaries")))


def hint(text, src, tgt):
    return glossary_mod.prompt_hint(GLOSSARY.find(text, src, tgt), tgt)


def translator(args, model):
    client = OllamaChatClient(args.ollama, model, temperature=args.temperature,
                              read_timeout=args.timeout)
    return TextTranslator(client, TranslatorSettings(), glossary_hint=hint)


def translate(tr, text, src, tgt, cancel_after_partial=False):
    cancel = threading.Event()
    t0 = time.time()
    result, progress, stopped_at = None, (0, 0), None
    try:
        for ev in tr.translate(text, src, tgt, cancel):
            if ev.type == "progress":
                progress = (ev.done, ev.total)
            elif ev.type == "partial" and cancel_after_partial and not cancel.is_set():
                cancel.set()
                stopped_at = time.time()
            elif ev.type == "result":
                result = ev
    except Cancelled:
        return {"cancelled_after_s": round(time.time() - (stopped_at or t0), 2)}
    return {"text": result.text, "warnings": result.warnings, "stats": result.stats,
            "seconds": round(time.time() - t0, 1), "progress": progress}


def layout_text(items):
    lines = []
    for n, it in enumerate(items):
        lines.append(it["src"])
        if n % 5 == 4:
            lines.append("")
    lines.append("Item\tDN 300\t17.6 MPa\t1RL21AA001")
    return "\n".join(lines)


def same_layout(src, out):
    import re
    return re.findall(r"\s*[\n\t]\s*", src) == re.findall(r"\s*[\n\t]\s*", out)


def run(args):
    items = json.load(open(args.testset, encoding="utf-8"))["items"]
    if args.limit:
        items = items[:args.limit]
    report = {"models": {}}
    for model in args.models:
        tr = translator(args, model)
        health = tr.health()
        m = report["models"][model] = {"health": health, "items": [], "text": {}, "long": {}}
        if not health.get("ok"):
            print(f"{model}: not available ({health.get('error')})")
            continue
        # item mode
        for it in items:
            try:
                r = translate(tr, it["src"], it["src_lang"], it["tgt_lang"])
            except TextAdapterError as e:
                r = {"text": "", "error": e.code, "warnings": [], "seconds": 0, "stats": {}}
            hyp = r["text"]
            m["items"].append({**pb.score(it, hyp, {"seconds": r["seconds"]}, "adapter", model),
                               "warnings": r["warnings"]})
            print(f"{model} {it['id']} chrF={m['items'][-1]['chrf']}")
        # text / long / cancel per direction
        for direction in sorted({(i["src_lang"], i["tgt_lang"]) for i in items}):
            group = [i for i in items if (i["src_lang"], i["tgt_lang"]) == direction]
            key = f"{direction[0]}->{direction[1]}"
            src = layout_text(group)
            r = translate(tr, src, *direction)
            out_lines = [ln for ln in r["text"].split("\n") if ln.strip()]
            refs = [i["ref"] for i in group]
            chrfs = [pb.chrf(h, ref) for h, ref in zip(out_lines, refs)]
            m["text"][key] = {"layout_exact": same_layout(src, r["text"]),
                              "chrf_mean": round(statistics.mean(chrfs), 1) if chrfs else 0,
                              "seconds": r["seconds"], "stats": r["stats"],
                              "warnings": r["warnings"], "output": r["text"]}
            long_src = "\n\n".join([src] * max(1, 12000 // (len(src) + 2)))
            r = translate(tr, long_src, *direction)
            m["long"][key] = {"chars": len(long_src), "layout_exact": same_layout(long_src, r["text"]),
                              "seconds": r["seconds"], "progress": r["progress"],
                              "stats": r["stats"], "warnings": r["warnings"]}
            m["long"][key]["cancel"] = translate(tr, long_src, *direction, cancel_after_partial=True)
            print(f"{model} {key}: layout={m['text'][key]['layout_exact']} "
                  f"long={m['long'][key]['seconds']}s cancel={m['long'][key]['cancel']}")
    return report


def write(report, out):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "text_adapter_bench.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    lines = ["# Text adapter benchmark", "",
             "| Model | chrF (items) | Numbers OK % | Terms % | Warnings | Text layout exact | "
             "Long: s / requests | Cancel, s |", "|---|---:|---:|---:|---:|---|---|---|"]
    for model, m in report["models"].items():
        its = m["items"]
        if not its:
            lines.append(f"| {model} | not available | | | | | | |")
            continue
        terms_hit = sum(i["terms_hit"] for i in its)
        terms_total = sum(i["terms_total"] for i in its) or 1
        lay = ", ".join(f"{k}: {v['layout_exact']}" for k, v in m["text"].items())
        longs = ", ".join(f"{k}: {v['seconds']} / {v['stats'].get('requests')}" for k, v in m["long"].items())
        canc = ", ".join(f"{k}: {v['cancel'].get('cancelled_after_s')}" for k, v in m["long"].items())
        lines.append(
            f"| {model} | {statistics.mean(i['chrf'] for i in its):.1f} | "
            f"{100 * sum(i['numbers_ok'] for i in its) / len(its):.0f} | "
            f"{100 * terms_hit / terms_total:.0f} | {sum(bool(i['warnings']) for i in its)} | "
            f"{lay} | {longs} | {canc} |")
    lines += ["", "## Outputs", ""]
    for model, m in report["models"].items():
        for i in m["items"]:
            lines.append(f"- {model} {i['id']} chrF {i['chrf']}: {i['hyp']}"
                         + (f"  ⚠ {'; '.join(i['warnings'])}" if i["warnings"] else ""))
    with open(os.path.join(out, "text_adapter_bench.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines[:4 + len(report["models"])]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ollama", required=True)
    ap.add_argument("--models", nargs="+", default=["translategemma:12b", "rinex20/translategemma3:12b"])
    ap.add_argument("--testset", default=pb.DEFAULT_SET)
    ap.add_argument("--out", default="bench-text")
    ap.add_argument("--temperature", type=float, default=0.1)
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)
    write(run(args), args.out)


if __name__ == "__main__":
    main()
