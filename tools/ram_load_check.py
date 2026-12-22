#!/usr/bin/env python3
"""RAM of Interpres-Atom under load, measured on the real process.

Starts the stack of ``tests/integration/stack.py`` (fake model, DocuTranslate
if it is installed, small quotas) and watches the resident memory of the
Interpres-Atom process while it gets

1. small documents one by one (the baseline);
2. files of 10-50 KB that need 60-400 MB when parsed, all at once;
3. large files that hardly compress, all at once;
4. uploads and translations whose connection is cut;
5. an archive that unpacks to more than is allowed.

Fails if memory exceeds baseline + quotas + the documented transfer peak, or
if anything stays reserved.  Synthetic documents only.

Usage:  python3 tools/ram_load_check.py [--clients 12] [--input-mb 48] [--parse-mb 420]
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import socket
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx                                                               # noqa: E402

from tests.integration.stack import Stack, docutranslate_bin                # noqa: E402
from tests.integration.synthetic_docs import short_docx                     # noqa: E402
from tests.integration.synthetic_office import (                            # noqa: E402
    edit_package, rich_pptx, rich_xlsx)

MB = 1024 * 1024
TRANSFER = 5.3                 # peak of sending one file on, in file sizes (DEPLOY.md)


# ── documents ───────────────────────────────────────────────────────────────
def dense_docx(n: int) -> bytes:
    extra = "<w:p><w:r><w:t>Check valve</w:t></w:r></w:p>" * n
    return edit_package(short_docx(), lambda name, t: t.replace("</w:p>", "</w:p>" + extra, 1)
                        if name == "word/document.xml" else t)


def dense_xlsx(n: int) -> bytes:
    return edit_package(rich_xlsx(), lambda name, t: t.replace("</sst>", "<si/>" * n + "</sst>")
                        if name == "xl/sharedStrings.xml" else t)


def dense_pptx(n: int) -> bytes:
    return edit_package(rich_pptx(), lambda name, t: t.replace("</a:p>", "</a:p>" + "<a:p/>" * n, 1)
                        if name == "ppt/slides/slide1.xml" else t)


def with_ballast(data: bytes, size: int, compress: bool = False) -> bytes:
    out = io.BytesIO(data)
    with zipfile.ZipFile(out, "a", zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED) as z:
        with z.open("docProps/ballast.bin", "w") as part:
            for _ in range(0, size, MB):
                part.write(bytes(MB) if compress else random.randbytes(MB))
    return out.getvalue()


# ── the server under test ───────────────────────────────────────────────────
class Server:
    def __init__(self, stack: Stack):
        self.stack = stack
        self.pid = stack.processes["interpres"].pid
        self.peak = 0
        self._stop = threading.Event()
        threading.Thread(target=self._watch, daemon=True).start()
        self.admin = httpx.Client(base_url=stack.web_url, trust_env=False, timeout=30,
                                  auth=("admin", stack.admin_password))

    def rss(self) -> int:
        with open(f"/proc/{self.pid}/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGESIZE")

    def _watch(self) -> None:
        while not self._stop.wait(0.005):
            try:
                self.peak = max(self.peak, self.rss())
            except OSError:
                return

    def close(self) -> None:
        self._stop.set()

    def session(self) -> httpx.Client:
        client = httpx.Client(base_url=self.stack.web_url, trust_env=False, timeout=240)
        client.get("/limits")
        return client

    def status(self) -> dict:
        resp = self.admin.get("/admin/status")
        resp.raise_for_status()
        return resp.json()

    def idle(self, timeout: float = 30) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            s = self.status()
            left = {"jobs": s["active_jobs"], "input": s["input_memory"]["bytes"],
                    "parse": s["parse_memory"]["bytes"],
                    "requests": s["input_memory"]["requests"] + s["parse_memory"]["requests"]}
            if not any(left.values()) or time.monotonic() > deadline:
                return left
            time.sleep(0.2)

    def translate(self, name: str, data: bytes) -> str:
        """"ok", "503", ... ; the result is dropped at once."""
        with closing(self.session()) as client:
            resp = client.post("/translate-file", files={"file": (name, data)},
                               data={"lang_from": "English", "lang_to": "Ukrainian"})
            if resp.status_code != 200:
                return str(resp.status_code)
            events = [json.loads(x[6:]) for x in resp.text.splitlines() if x.startswith("data: ")]
            links = [e for e in events if e["type"] == "download"]
            if links:
                client.post("/results/release",
                            json={"ids": [e["result_id"] for e in links]})
                return "ok"
            return "error: " + next((e["text"] for e in events if e["type"] == "error"), "?")

    def cut_upload(self, data: bytes) -> str:
        host, port = self.stack.web_url.removeprefix("http://").split(":")
        with socket.create_connection((host, int(port))) as s:
            s.sendall((f"POST /translate-file HTTP/1.1\r\nHost: {host}\r\nContent-Type: multipart/"
                       f"form-data; boundary=x\r\nContent-Length: {len(data)}\r\n\r\n").encode())
            s.sendall(data[:len(data) // 2])
            time.sleep(0.05)
        return "cut during the upload"

    def cut_translation(self, name: str, data: bytes) -> str:
        with closing(self.session()) as client, client.stream(
                "POST", "/translate-file", files={"file": (name, data)},
                data={"lang_to": "Ukrainian"}) as resp:
            lines = resp.iter_lines()
            next(lines, None)
            time.sleep(random.random())
            return "cut during the translation" if resp.status_code == 200 \
                else str(resp.status_code)


def together(calls: list) -> Counter:
    results: list = [None] * len(calls)

    def run(i, call):
        try:
            results[i] = call()
        except Exception as e:
            results[i] = type(e).__name__
    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return Counter(results)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--clients", type=int, default=12)
    ap.add_argument("--input-mb", type=int, default=48)
    ap.add_argument("--parse-mb", type=int, default=420)
    ap.add_argument("--rounds", type=int, default=1, help="repeat, to see that RAM levels off")
    ap.add_argument("--builtin", action="store_true", help="without DocuTranslate")
    args = ap.parse_args()
    n = args.clients
    failures = []
    with tempfile.TemporaryDirectory(prefix="ram_check_") as folder:
        stack = Stack(Path(folder), docutranslate=None if args.builtin else docutranslate_bin(),
                      config={"max_upload_mb": 12, "max_chars": 1_000_000},
                      env={"INTERPRES_INPUT_MAX_MB": str(args.input_mb),
                           "INTERPRES_PARSE_MAX_MB": str(args.parse_mb),
                           "INTERPRES_MAX_JOBS": "200",
                           "INTERPRES_DOCUTRANSLATE_MAX_JOBS": "200",
                           "INTERPRES_RESULT_MAX_MB": "64"}).start()
        server = Server(stack)
        try:
            print("engine:", "DocuTranslate" if stack.docutranslate else "built-in")
            small = [("a.docx", short_docx()), ("a.xlsx", rich_xlsx()), ("a.pptx", rich_pptx())]
            print("small:", dict(together([lambda d=d: server.translate(*d) for d in small])))
            base = server.rss()
            print(f"baseline: {base / MB:.0f} MB")
            big = 10 * MB
            limit = base / MB + args.input_mb + args.parse_mb + 64 + TRANSFER * big / MB
            dense = [("d.xlsx", dense_xlsx(600_000)), ("d.docx", dense_docx(12_000)),
                     ("d.pptx", dense_pptx(150_000))]
            large = [("l.docx", with_ballast(short_docx(), big)),
                     ("l.xlsx", with_ballast(rich_xlsx(), big))]
            bomb = with_ballast(short_docx(), 600 * MB, compress=True)
            print("dense files:", ", ".join(f"{k} {len(d) // 1024} KB" for k, d in dense))

            def phase(title, calls):
                server.peak = 0
                started = time.monotonic()
                got = together(calls)
                left = server.idle()
                print(f"{title}: {dict(got)}; peak {server.peak / MB:.0f} MB, "
                      f"after {server.rss() / MB:.0f} MB, {time.monotonic() - started:.0f} s, "
                      f"left {left}")
                if server.peak / MB > limit:
                    failures.append(f"{title}: peak over {limit:.0f} MB")
                if any(left.values()):
                    failures.append(f"{title}: something stays reserved")
                return got

            for _ in range(args.rounds):
                for title, docs in (("dense files", dense), ("files of 10 MB", large)):
                    got = phase(f"{n} {title} at once",
                                [lambda d=docs[i % len(docs)]: server.translate(*d)
                                 for i in range(n)])
                    if not got["ok"] or not got["503"] or len(got) != 2:
                        failures.append(f"{title}: expected some translated, the rest refused")
                phase(f"{2 * n} cut connections",
                      [lambda i=i: server.cut_upload(large[0][1]) if i % 2 else
                       server.cut_translation(*(dense + small)[i // 2 % 6])
                       for i in range(2 * n)])
            server.peak = 0
            got = phase("archive of 600 MB in a small file",
                        [lambda: server.translate("b.docx", bomb)])
            if set(got) != {"413"}:
                failures.append("the archive was not refused")
            print("small again:",
                  dict(together([lambda d=d: server.translate(*d) for d in small])))
            print(f"allowed peak: {limit:.0f} MB")
        finally:
            server.close()
            stack.stop()
    for f in failures:
        print("FAILED:", f)
    print("OK" if not failures else f"{len(failures)} failure(s)")
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
