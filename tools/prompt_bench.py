"""Compare prompt formats for TranslateGemma models on the test corpus.

Runs against a local Ollama server, nothing leaves the network:

    python tools/prompt_bench.py --ollama http://OLLAMA_HOST:11434 \
        --models translategemma:12b rinex20/translategemma3:12b \
        --out bench-results

Variants:
  current      "Translate to <Lang>:\n\n<text>"  (Interpres Atom text mode)
  official     official TranslateGemma prompt with language names and codes
  json_batch   current document mode: JSON object of segments in one request
  current_gloss / json_gloss   the same with glossary terms found in the text

Metrics per output: chrF (character n-gram F-score vs reference, 0-100),
number preservation, terminology hits, extra-text flag, latency, tokens.
Automatic metrics are only a guide; the report lists every output for
review by a domain expert.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import statistics
import sys
import time

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import glossary as glossary_mod  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SET = os.path.join(HERE, "..", "tests", "corpus", "testset_nuclear_en_uk.json")

LANG_CODES = {"English": "en", "Ukrainian": "uk", "German": "de", "French": "fr",
              "Polish": "pl", "Russian": "ru", "Czech": "cs", "Slovak": "sk"}


# ── prompts ──────────────────────────────────────────────────────────────────
def prompt_current(text, src, tgt):
    return f"Translate to {tgt}:\n\n{text}"


def prompt_official(text, src, tgt):
    s, t = LANG_CODES.get(src, src), LANG_CODES.get(tgt, tgt)
    return (
        f"You are a professional {src} ({s}) to {tgt} ({t}) translator. Your goal is to "
        f"accurately convey the meaning and nuances of the original {src} text while adhering "
        f"to {tgt} grammar, vocabulary, and cultural sensitivities.\n"
        f"Produce only the {tgt} translation, without any additional explanations or "
        f"commentary. Please translate the following {src} text into {tgt}:\n\n\n{text}"
    )


GLOSSARY = glossary_mod.Glossary(glossary_mod.load_dir(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "glossaries")))


def hint(text, src, tgt):
    return glossary_mod.prompt_hint(GLOSSARY.find(text, src, tgt), tgt)


def prompt_current_gloss(text, src, tgt):
    return hint(text, src, tgt) + prompt_current(text, src, tgt)


def prompt_json_gloss(batch, tgt):
    return hint("\n".join(batch.values()), "auto", tgt) + prompt_json(batch, tgt)


def prompt_json(batch, tgt):
    return (
        f"Translate each JSON value into {tgt}. "
        "Return ONLY a valid JSON object with exactly the same keys and translated values. "
        "Do not add commentary.\n\n" + json.dumps(batch, ensure_ascii=False)
    )


# ── metrics ──────────────────────────────────────────────────────────────────
def chrf(hyp: str, ref: str, n: int = 6, beta: float = 2.0) -> float:
    def grams(s, k):
        s = re.sub(r"\s+", " ", s.strip())
        return collections.Counter(s[i:i + k] for i in range(len(s) - k + 1))

    precisions, recalls = [], []
    for k in range(1, n + 1):
        h, r = grams(hyp, k), grams(ref, k)
        if not h or not r:
            continue
        overlap = sum((h & r).values())
        precisions.append(overlap / sum(h.values()))
        recalls.append(overlap / sum(r.values()))
    if not precisions:
        return 0.0
    p, r = statistics.mean(precisions), statistics.mean(recalls)
    if p + r == 0:
        return 0.0
    return 100 * (1 + beta ** 2) * p * r / (beta ** 2 * p + r)


_NUM = re.compile(r"\d+(?:[.,]\d+)*")


def numbers(s: str) -> collections.Counter:
    return collections.Counter(m.replace(",", ".") for m in _NUM.findall(s))


def numbers_ok(src: str, hyp: str) -> bool:
    return not (numbers(src) - numbers(hyp))


def term_hits(hyp: str, terms) -> tuple[int, int]:
    hit = sum(1 for alts in terms if any(re.search(a, hyp, re.I) for a in alts))
    return hit, len(terms)


def extra_text(hyp: str, src: str) -> bool:
    """Heuristic: output has commentary, quotes or many more lines than source."""
    low = hyp.lower()
    markers = ("here is", "translation:", "переклад:", "ось переклад", "note:", "примітка:")
    return (any(m in low for m in markers)
            or hyp.count("\n") > src.count("\n") + 1
            or (hyp.startswith('"') and hyp.endswith('"') and not src.startswith('"')))


# ── Ollama ───────────────────────────────────────────────────────────────────
def chat(base, model, content, temperature, timeout):
    t0 = time.time()
    resp = requests.post(f"{base}/api/chat", json={
        "model": model, "stream": False,
        "messages": [{"role": "user", "content": content}],
        "options": {"temperature": temperature, "num_predict": 2048},
    }, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    return ((data.get("message") or {}).get("content") or "").strip(), {
        "seconds": round(time.time() - t0, 2),
        "tok_in": data.get("prompt_eval_count", 0),
        "tok_out": data.get("eval_count", 0),
    }


def parse_json_reply(text):
    text = text.strip()
    for fence in ("```json", "```"):
        if text.startswith(fence):
            text = text[len(fence):]
            break
    if text.endswith("```"):
        text = text[:-3]
    try:
        obj = json.loads(text.strip())
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


# ── runner ───────────────────────────────────────────────────────────────────
def score(item, hyp, meta, variant, model):
    hit, total = term_hits(hyp, item["terms"])
    return {
        "id": item["id"], "model": model, "variant": variant,
        "src": item["src"], "ref": item["ref"], "hyp": hyp,
        "chrf": round(chrf(hyp, item["ref"]), 1),
        "numbers_ok": numbers_ok(item["src"], hyp),
        "terms_hit": hit, "terms_total": total,
        "extra_text": extra_text(hyp, item["src"]),
        **meta,
    }


def run(args):
    items = json.load(open(args.testset, encoding="utf-8"))["items"]
    if args.limit:
        items = items[:args.limit]
    results = []
    for model in args.models:
        print(f"== {model}", file=sys.stderr)
        # warm-up so model loading time is not counted
        chat(args.ollama, model, "Translate to Ukrainian:\n\nHello.", args.temperature, args.timeout)
        for variant, build in (("current", prompt_current), ("official", prompt_official),
                               ("current_gloss", prompt_current_gloss)):
            if args.variants and variant not in args.variants:
                continue
            for it in items:
                try:
                    hyp, meta = chat(args.ollama, model, build(it["src"], it["src_lang"], it["tgt_lang"]),
                                     args.temperature, args.timeout)
                except Exception as e:  # keep going, record the failure
                    hyp, meta = "", {"seconds": 0, "tok_in": 0, "tok_out": 0, "error": str(e)}
                results.append(score(it, hyp, meta, variant, model))
                print(f"  {variant:8} {it['id']} {results[-1]['chrf']:5.1f} {meta['seconds']}s",
                      file=sys.stderr)
        # json_batch: group by language pair, batches of --batch
        groups = collections.defaultdict(list)
        for it in items:
            groups[(it["src_lang"], it["tgt_lang"])].append(it)
        json_variants = [(v, b) for v, b in (("json_batch", prompt_json), ("json_gloss", prompt_json_gloss))
                         if not args.variants or v in args.variants]
        for (variant, build), ((src, tgt), group) in (
                (vb, g) for vb in json_variants for g in groups.items()):
            for i in range(0, len(group), args.batch):
                chunk = group[i:i + args.batch]
                batch = {str(n + 1): it["src"] for n, it in enumerate(chunk)}
                try:
                    reply, meta = chat(args.ollama, model, build(batch, tgt),
                                       args.temperature, args.timeout)
                    parsed = parse_json_reply(reply)
                except Exception as e:
                    parsed, meta = None, {"seconds": 0, "tok_in": 0, "tok_out": 0, "error": str(e)}
                share = {k: (v / len(chunk) if isinstance(v, (int, float)) else v)
                         for k, v in meta.items()}
                for n, it in enumerate(chunk):
                    hyp = (parsed or {}).get(str(n + 1), "")
                    row = score(it, hyp if isinstance(hyp, str) else "", share, variant, model)
                    row["json_valid"] = parsed is not None
                    results.append(row)
                print(f"  {variant} {src}->{tgt} batch {i // args.batch + 1} "
                      f"valid={parsed is not None} {meta['seconds']}s", file=sys.stderr)
    return results


def summarize(results):
    groups = collections.defaultdict(list)
    for r in results:
        groups[(r["model"], r["variant"])].append(r)
    rows = []
    for (model, variant), rs in groups.items():
        rows.append({
            "model": model, "variant": variant, "n": len(rs),
            "chrf": round(statistics.mean(r["chrf"] for r in rs), 1),
            "numbers_ok_pct": round(100 * sum(r["numbers_ok"] for r in rs) / len(rs), 1),
            "terms_pct": round(100 * sum(r["terms_hit"] for r in rs)
                               / max(1, sum(r["terms_total"] for r in rs)), 1),
            "extra_text": sum(r["extra_text"] for r in rs),
            "empty": sum(1 for r in rs if not r["hyp"]),
            "seconds_total": round(sum(r["seconds"] for r in rs), 1),
            "tok_in": int(sum(r["tok_in"] for r in rs)),
            "tok_out": int(sum(r["tok_out"] for r in rs)),
        })
    return rows


def write_report(results, summary, out):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "results.json"), "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "results": results}, f, ensure_ascii=False, indent=1)
    lines = ["# Порівняння форматів запиту", "",
             "| Модель | Варіант | chrF | Числа OK, % | Терміни, % | Зайвий текст | Порожні | Час, с | Токени вх/вих |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for s in summary:
        lines.append(f"| {s['model']} | {s['variant']} | {s['chrf']} | {s['numbers_ok_pct']} | "
                     f"{s['terms_pct']} | {s['extra_text']} | {s['empty']} | {s['seconds_total']} | "
                     f"{s['tok_in']}/{s['tok_out']} |")
    lines += ["", "## Усі переклади для фахової перевірки", ""]
    by_id = collections.defaultdict(list)
    for r in results:
        by_id[r["id"]].append(r)
    for item_id, rs in by_id.items():
        lines += [f"### {item_id}", f"- Оригінал: {rs[0]['src']}", f"- Еталон: {rs[0]['ref']}"]
        for r in rs:
            flags = []
            if not r["numbers_ok"]:
                flags.append("числа")
            if r["terms_hit"] < r["terms_total"]:
                flags.append(f"терміни {r['terms_hit']}/{r['terms_total']}")
            if r["extra_text"]:
                flags.append("зайвий текст")
            flag = f" ⚠ {', '.join(flags)}" if flags else ""
            lines.append(f"- `{r['model']}` / {r['variant']} (chrF {r['chrf']}){flag}: {r['hyp']}")
        lines.append("")
    with open(os.path.join(out, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ollama", required=True, help="Ollama base URL, e.g. http://host:11434")
    ap.add_argument("--models", nargs="+", required=True)
    ap.add_argument("--testset", default=DEFAULT_SET)
    ap.add_argument("--out", default="bench-results")
    ap.add_argument("--temperature", type=float, default=0.1)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--batch", type=int, default=8, help="segments per JSON request")
    ap.add_argument("--variants", nargs="*", default=[],
                    help="only these variants (default: all)")
    ap.add_argument("--limit", type=int, default=0, help="only the first N items (smoke test)")
    args = ap.parse_args(argv)
    args.ollama = args.ollama.rstrip("/")
    results = run(args)
    summary = summarize(results)
    write_report(results, summary, args.out)
    for s in summary:
        print(json.dumps(s, ensure_ascii=False))
    print(f"Report: {os.path.join(args.out, 'report.md')}", file=sys.stderr)


if __name__ == "__main__":
    main()
