#!/usr/bin/env python3
"""Laboratory comparison of models on the /polyglot page (synthetic texts).

Runs tests/corpus/polyglot_npp_cases.json, or one long text, through the web address, that is
through the same gateway and queue as the users, and prints the translations
side by side with the measurements.  Nothing is written to disk.

    python tools/polyglot_compare.py http://127.0.0.1:7862 --glossary both

A long text for the acceptance test (docs/v2/adapters/POLYGLOT.md): --report
takes tests/corpus/polyglot_report.json, --text FILE your own UTF-8 file.  With
--glossary both every model runs with and without the glossaries.

Each model runs in the mode "auto" (request by model) and, with --control,
also "polyglot" (Polyglot's own request).  The counts are not a quality score:
"terms" only says whether the expected words are visible.  A person has to
read the translations.  Hy-MT3 works with temperature 0.7, so its answers
differ from run to run: use --repeat.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import requests

MODELS = ["hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0", "rinex20/translategemma3:12b"]
CASES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "corpus",
                     "polyglot_npp_cases.json")


COMPLETENESS = {"complete": "втрат не виявлено", "unconfirmed": "не підтверджено", "lost": "НЕПОВНИЙ"}


def report_text() -> str:
    with open(os.path.join(os.path.dirname(CASES), "polyglot_report.json"), encoding="utf-8") as fh:
        return "".join("\n" * (row["before"] + 1) + row["lead"] + row["en"]
                       for row in json.load(fh)).strip()


def translate(session, url: str, text: str, model: str, mode: str, glossary: bool) -> dict:
    body = {"text": text, "lang_from": "English", "lang_to": "Ukrainian", "model": model,
            "mode": mode, "use_shared_glossary": glossary, "use_npp_glossary": glossary}
    with session.post(url + "/polyglot/translate", json=body, stream=True,
                      timeout=(10, 1200)) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            event = json.loads(line[6:]) if line.startswith(b"data: ") else {}
            if event.get("type") == "result":
                return event
            if event.get("type") == "error":
                return {"error": event["text"]}
    return {"error": "потік закінчився без результату"}


def run_cases(session, url, cases, model, mode, glossary, repeat, name) -> bool:
    print(f"\n--- {name}")
    total = {"found": 0, "in_prompt": 0, "detected": 0, "ms": 0, "notes": 0, "partial": 0, "unconfirmed": 0, "lost": 0}
    failed = False
    for case in cases:
        print(f"\n[{case['id']}] {case['text']}")
        for _ in range(repeat):
            r = translate(session, url, case["text"], model, mode, glossary)
            if "error" in r:
                failed = True
                print("  ПОМИЛКА:", r["error"])
                continue
            ms, terms, layout = r["duration_ms"] - r["queue_ms"], r["terms"], r["structure"]
            print("  ->", r["text"].replace("\n", "\n     "))
            print(f"     {ms / 1000:.1f} с, частин {r['chunks']}, контекст {r['ctx_used']}/{r['num_ctx']}, "
                  f"терміни: знайдено {terms['found']}, передано {terms['in_prompt']}, "
                  f"виявлено {terms['detected']}")
            if layout:
                print(f"     абзаців: в оригіналі {layout['source']}, від моделі {layout['model']}, "
                      f"у результаті {layout['result']}")
            notes = r["warnings"] + [f"[{c['kind']}] {c['text']}" for c in r["checks"]]
            print(f"     стан: {r['status']}, повнота: {COMPLETENESS[r['completeness']]}, зауважень: {len(notes)}")
            for note in notes + [f"[terms] {t['source']} → {t['target']}" for t in terms["review"]]:
                print("       ·", note)
            for key in ("found", "in_prompt", "detected"):
                total[key] += terms[key]
            total["ms"] += ms
            total["notes"] += len(notes)
            total["partial"] += r["status"] == "partial"
            total["unconfirmed"] += r["completeness"] == "unconfirmed"
            total["lost"] += (layout or {}).get("lost", 0)
    print(f"\nРазом ({name}): {total['ms'] / 1000:.1f} с; терміни: знайдено {total['found']}, "
          f"передано {total['in_prompt']}, виявлено {total['detected']}; "
          f"зауважень: {total['notes']}, неповних перекладів: {total['partial']} "
          f"(утрачених рядків {total['lost']}), повноту не підтверджено: {total['unconfirmed']}")
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("--model", action="append",
                    help="default: Hy-MT3-7B Q8_0 and TranslateGemma 12B")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--control", action="store_true", help="also Polyglot's own request")
    ap.add_argument("--glossary", choices=("on", "off", "both"), default="on")
    ap.add_argument("--report", action="store_true", help="the synthetic report as one text")
    ap.add_argument("--text", metavar="FILE", help="this file as one text")
    args = ap.parse_args()
    args.model = args.model or MODELS
    url = args.url.rstrip("/")
    if args.report:
        cases = [{"id": "report", "text": report_text()}]
    elif args.text:
        with open(args.text, encoding="utf-8") as fh:
            cases = [{"id": "text", "text": fh.read()}]
    else:
        with open(CASES, encoding="utf-8") as fh:
            cases = json.load(fh)
    session = requests.Session()
    session.trust_env = False
    failed = False
    glossaries = {"on": (True,), "off": (False,), "both": (False, True)}[args.glossary]
    for model in args.model:
        # load the model first, so that loading is not counted in the times below
        first = translate(session, url, "Test.", model, "auto", False)
        if "error" in first:
            print(f"\n=== {model}: {first['error']}")
            failed = True
            continue
        print(f"\n=== {model}: перший запит разом із завантаженням моделі "
              f"{(first['duration_ms'] - first['queue_ms']) / 1000:.1f} с")
        for mode in ("auto", "polyglot") if args.control else ("auto",):
            for glossary in glossaries:
                name = f"{model} · {mode} · глосарії {'увімкнено' if glossary else 'вимкнено'}"
                failed |= run_cases(session, url, cases, model, mode, glossary, args.repeat, name)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
