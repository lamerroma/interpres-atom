"""Acceptance of the whole path: browser -> Interpres-Atom -> DocuTranslate ->
Ollama Gateway -> Ollama.  Nothing here talks to Ollama directly.

In the laboratory (docs/v2/LAB_BETA1.md) it runs against the deployed stack:

  INTERPRES_IT_WEB_URL             the web UI, e.g. http://<server>:7862
  INTERPRES_IT_GATEWAY_URL         the gateway, http://<gateway>:11435
  INTERPRES_IT_GATEWAY_MONITOR_TOKEN   its monitor token (read-only status)
  INTERPRES_IT_FORMATS             default docx,xlsx,pptx
  INTERPRES_IT_TIMEOUT             seconds per document, default 900
  INTERPRES_IT_GATEWAY_DOWN=1      the gateway was stopped on purpose: only
                                   check that nothing is translated past it

Without INTERPRES_IT_WEB_URL the module starts the stack itself as separate
processes with a fake model; that needs DocuTranslate and is skipped without
it.  Synthetic documents only.
"""

from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from tests.integration.office_checks import check_docx, check_pptx, check_xlsx
from tests.integration.stack import Stack, docutranslate_bin
from tests.integration.synthetic_docs import (
    ITEMS, NUMBERS, items_document, items_texts, long_docx, short_docx, structure)
from tests.integration.synthetic_office import rich_pptx, rich_xlsx
from tests.integration.test_shared_queue import Stream, wait_until

WEB = os.environ.get("INTERPRES_IT_WEB_URL", "").rstrip("/")
GATEWAY = os.environ.get("INTERPRES_IT_GATEWAY_URL", "").rstrip("/")
MONITOR = os.environ.get("INTERPRES_IT_GATEWAY_MONITOR_TOKEN", "")
FORMATS = os.environ.get("INTERPRES_IT_FORMATS", "docx,xlsx,pptx").split(",")
TIMEOUT = float(os.environ.get("INTERPRES_IT_TIMEOUT", "900"))
DOWN = os.environ.get("INTERPRES_IT_GATEWAY_DOWN") == "1"

pytestmark = pytest.mark.skipif(not WEB and not docutranslate_bin(),
                                reason="no stack given and DocuTranslate is not installed")


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    if WEB:
        if not DOWN and not (GATEWAY and MONITOR):
            pytest.fail("set INTERPRES_IT_GATEWAY_URL and INTERPRES_IT_GATEWAY_MONITOR_TOKEN: "
                        "without them the path through the gateway cannot be proved")
        yield SimpleNamespace(web_url=WEB, gateway_url=GATEWAY, monitor_token=MONITOR, own=False)
        return
    s = Stack(tmp_path_factory.mktemp("stack"), docutranslate=docutranslate_bin())
    s.own = True
    s.start()
    yield s
    s.stop()


def session(stack) -> httpx.Client:
    client = httpx.Client(base_url=stack.web_url, timeout=TIMEOUT, trust_env=False)
    client.get("/limits").raise_for_status()
    return client


class Watch:
    """What the gateway did during a block of the test."""

    def __init__(self, stack):
        self.stack = stack
        self.kinds, self.peak = set(), 0
        self._stop = threading.Event()

    def status(self) -> dict:
        resp = httpx.get(self.stack.gateway_url + "/gateway/v1/status", timeout=10,
                         trust_env=False,
                         headers={"Authorization": "Bearer " + self.stack.monitor_token})
        resp.raise_for_status()
        return resp.json()

    def _sample(self):
        while not self._stop.wait(0.02 if self.stack.own else 0.1):
            queue = self.status()["queue"]
            for part in ("active_by_kind", "waiting_by_kind"):
                self.kinds |= {k for k, n in queue[part].items() if n}
            self.peak = max(self.peak, queue["active"] + queue["waiting"])

    def __enter__(self):
        self.before = self.status()["counters"]
        self.thread = threading.Thread(target=self._sample, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self.thread.join(15)
        after = self.status()
        self.after = after
        self.calls = after["counters"].get("completed", 0) - self.before.get("completed", 0)


def documents():
    made = {"docx": short_docx, "xlsx": rich_xlsx, "pptx": rich_pptx}
    return [(f, made[f]) for f in FORMATS]


def check_document(fmt, source, result):
    if fmt == "docx":
        a, b = structure(source), structure(result)
        assert (a["paragraphs"], a["tables"], a["cells"]) == \
               (b["paragraphs"], b["tables"], b["cells"])
        assert a["text"] != b["text"]
        check_docx(source, result)         # spelling of numbers, values, units, format
        assert not [n for n in NUMBERS if n in a["text"] and n not in b["text"]]
    else:
        {"xlsx": check_xlsx, "pptx": check_pptx}[fmt](source, result)


def translate(client, data, fmt):
    run = Stream(client, doc=data, name=f"test.{fmt}").join(TIMEOUT)
    assert not run.of("error"), run.events
    return client.get(run.of("download")[0]["url"]).content


up = pytest.mark.skipif(DOWN, reason="the gateway is stopped on purpose")


@up
def test_text(stack):
    with Watch(stack) as gw:
        run = Stream(session(stack), text="The design pressure is 12.5 MPa.").join(TIMEOUT)
    assert not run.of("error"), run.events
    assert "12.5" in run.of("result")[0]["text"]
    assert gw.calls >= 1, "the text was translated past the gateway"


@up
@pytest.mark.parametrize("fmt,make", documents(), ids=lambda x: x if isinstance(x, str) else "")
def test_document(stack, fmt, make):
    source = make()
    with Watch(stack) as gw:
        result = translate(session(stack), source, fmt)
    check_document(fmt, source, result)
    assert gw.calls >= 1, "the document was translated past the gateway"
    assert "text" not in gw.kinds


@up
@pytest.mark.parametrize("fmt", FORMATS)
def test_every_item_and_value_survives(stack, fmt):
    """Whatever the model did: each of the 60 items is in its place with its id
    and values, and a document with refused translations is not a success."""
    client = session(stack)
    run = Stream(client, doc=items_document(fmt), name=f"items.{fmt}").join(TIMEOUT)
    assert not run.of("error"), run.events
    done = run.of("download")[0]
    result = items_texts(client.get(done["url"]).content, fmt)
    assert len(result) == len(ITEMS)
    kept = [src for src, out in zip(ITEMS, result) if src == out]
    print(f"\n{fmt}: {done['status']}, left in the source language: {len(kept)} of {len(ITEMS)}")
    for event in run.of("log"):
        print("  " + event["text"])
    wrong = [out for n, out in enumerate(result, 1)
             if f"W-{n:03d}" not in out or f"{n}.75" not in out]
    assert not wrong
    assert not kept or done["status"] == "partial"
    assert len(kept) < len(ITEMS)


@up
def test_everything_at_once_in_one_queue(stack):
    """One slot for all: documents and texts of several users wait in the same
    queue, and each user gets their own result."""
    if stack.own:
        stack.ollama.delay, stack.ollama.doc_delay = 0.02, 0.2
    sources = [(fmt, make()) for fmt, make in documents()]
    results = {}
    with Watch(stack) as gw:
        def work(n, fmt, data):
            results[n] = translate(session(stack), data, fmt)
        threads = [threading.Thread(target=work, args=(n, *s)) for n, s in enumerate(sources)]
        for t in threads:
            t.start()
        assert wait_until(lambda: "file" in gw.kinds or len(results) == len(sources), TIMEOUT)
        texts = [Stream(session(stack), text=f"Close valve V-{n}.") for n in range(3)]
        for n, run in enumerate(texts):
            run.join(TIMEOUT)
            assert f"V-{n}" in run.of("result")[0]["text"], run.events
        for t in threads:
            t.join(TIMEOUT)
    if stack.own:
        stack.ollama.delay = stack.ollama.doc_delay = 0
    assert len(results) == len(sources)
    for n, (fmt, data) in enumerate(sources):
        check_document(fmt, data, results[n])
    assert gw.kinds == {"text", "file"} and gw.peak > 1
    assert gw.after["queue"]["active"] == gw.after["queue"]["waiting"] == 0


@up
def test_admin_panel_sees_the_services(stack):
    if not stack.own:
        pytest.skip("needs the admin password of the stack")
    s = httpx.get(stack.web_url + "/admin/status", auth=("admin", stack.admin_password),
                  timeout=30, trust_env=False).json()
    assert s["gateway"]["problem"] is None and s["gateway"]["queue"]["slots"] == 1
    assert s["gateway"]["models"][0]["size_vram_bytes"] > 0
    assert s["ollama_ok"] and s["model_available"]
    assert s["docutranslate"]["ok"] and s["docutranslate"]["formats"] == ["docx", "xlsx", "pptx"]
    assert s["builtin_formats"] == ["pdf", "txt"]
    assert stack._tokens[0] not in str(s) and stack._tokens[1] not in str(s)


def test_stop_frees_the_queue(stack):
    if stack.own:
        stack.ollama.doc_delay = 1.0
    client = session(stack)
    with Watch(stack) as gw:
        run = Stream(client, doc=long_docx(40), name="long.docx")
        assert wait_until(lambda: "file" in gw.kinds or run.of("done"), TIMEOUT)
        assert client.post(f"/stop/{run.id}").status_code == 200
        run.join(60)
        assert not run.of("download")
        assert wait_until(lambda: gw.status()["queue"]["active"] == 0, 30)
    if stack.own:
        stack.ollama.doc_delay = 0


def test_nothing_is_translated_without_the_gateway(stack):
    """The proof that no other way to the model exists."""
    if not stack.own and not DOWN:
        pytest.skip("stop the gateway, then set INTERPRES_IT_GATEWAY_DOWN=1")
    if stack.own:
        stack.stop_gateway()
        calls = len(stack.ollama.calls)
    try:
        time.sleep(0 if stack.own else 1)
        runs = [Stream(session(stack), text="Close the valve.")]
        runs += [Stream(session(stack), doc=make(), name=f"test.{fmt}")
                 for fmt, make in documents()]
        for run in runs:
            run.join(TIMEOUT)
            assert run.of("error") and not run.of("result") and not run.of("download"), run.events
        if stack.own:
            assert len(stack.ollama.calls) == calls
    finally:
        if stack.own:
            stack.start_gateway()
    if stack.own:                      # and it works again without a restart
        test_text(stack)
