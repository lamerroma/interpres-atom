#!/usr/bin/env python3
"""Laboratory comparison of models on the /polyglot page (synthetic texts).

Runs tests/corpus/polyglot_npp_cases.json through the web address, that is
through the same gateway and queue as the users, and prints the translations
side by side with the measurements.  Nothing is written to disk.

    python tools/polyglot_compare.py http://127.0.0.1:7862 \
        --model rinex20/translategemma3:12b --model hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0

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

CASES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "corpus",
                     "polyglot_npp_cases.json")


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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("--model", action="append", required=True)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--control", action="store_true", help="also Polyglot's own request")
    ap.add_argument("--no-glossary", action="store_true")
    args = ap.parse_args()
    url = args.url.rstrip("/")
    with open(CASES, encoding="utf-8") as fh:
        cases = json.load(fh)
    session = requests.Session()
    session.trust_env = False
    failed = False
    for model in args.model:
        for mode in ("auto", "polyglot") if args.control else ("auto",):
            print(f"\n=== {model} · {mode}")
            # load the model first, so that loading is not counted in the times
            translate(session, url, "Test.", model, mode, False)
            total = {"found": 0, "in_prompt": 0, "detected": 0, "ms": 0, "warnings": 0}
            for case in cases:
                print(f"\n[{case['id']}] {case['text']}")
                for _ in range(args.repeat):
                    r = translate(session, url, case["text"], model, mode, not args.no_glossary)
                    if "error" in r:
                        failed = True
                        print("  ПОМИЛКА:", r["error"])
                        continue
                    ms, terms = r["duration_ms"] - r["queue_ms"], r["terms"]
                    print("  ->", r["text"].replace("\n", "\n     "))
                    print(f"     {ms / 1000:.1f} с, контекст {r['ctx_used']}/{r['num_ctx']}, терміни: "
                          f"знайдено {terms['found']}, передано {terms['in_prompt']}, "
                          f"виявлено {terms['detected']}")
                    notes = [f"{t['source']} → {t['target']}" for t in terms["review"]]
                    notes += [f"немає {a}" for a in r["missing_abbreviations"]] + r["warnings"]
                    if notes:
                        print("     перевірити:", "; ".join(notes))
                    for key in ("found", "in_prompt", "detected"):
                        total[key] += terms[key]
                    total["ms"] += ms
                    total["warnings"] += len(r["warnings"])
            print(f"\nРазом: {total['ms'] / 1000:.1f} с; терміни: знайдено {total['found']}, "
                  f"передано {total['in_prompt']}, виявлено {total['detected']}; "
                  f"попереджень: {total['warnings']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
