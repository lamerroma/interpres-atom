"""Text and documents through one authorized Ollama Gateway (Issues #4, #7, #8).

Real processes on 127.0.0.1: fake Ollama (``/api/chat`` for text and
``/v1/chat/completions`` for DocuTranslate), the real gateway (one slot),
a real DocuTranslate server with ``TMPDIR`` in a test directory, and
Interpres-Atom.  Browsers are ``httpx`` clients with their own cookies.
Synthetic documents only; no GPU.

DocuTranslate is started from ``INTERPRES_IT_DOCUTRANSLATE_BIN`` or the
``docutranslate`` command on PATH (``pip install docutranslate==1.7.11``);
without it the module is skipped.

Covered: document translation via the web UI endpoint, text + document at
once in one fair queue, cancel of an active and of a queued document, a
browser disconnect, backend failures, a foreign job id, and no document
files left in DocuTranslate's temporary directory.
"""

from __future__ import annotations

import io
import json
import re
import os
import shutil
import socket
import subprocess
import threading
import time
from unittest.mock import patch

import httpx
import pytest
from docx import Document

import text_adapter
import translate_server as server
from adapters.docutranslate import DocuTranslateAdapter, DocuTranslateConfig
from ollama_gateway.app import create_app
from ollama_gateway.config import Client, Settings
from tests.gateway.servers import ServerThread, free_port
from tests.integration.fake_ollama import FakeOllama
from tests.integration.synthetic_docs import long_docx, short_docx

IA = "ia-token-0123456789abcdef"
DT = "dt-token-0123456789abcdef"
MODEL = "rinex20/translategemma3:12b"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

DT_BIN = os.environ.get("INTERPRES_IT_DOCUTRANSLATE_BIN") or shutil.which("docutranslate")
pytestmark = pytest.mark.skipif(not DT_BIN, reason="DocuTranslate is not installed")


# ── servers ─────────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def ollama():
    srv = FakeOllama().start()
    yield srv
    srv.stop()


@pytest.fixture(scope="module")
def gateway(ollama):
    s = Settings(ollama_url=ollama.url,
                 clients=(Client("interpres", IA, ("text", "file")),
                          Client("docutranslate", DT, ("file",))),
                 gpu_metrics="off", status_cache_seconds=0, abort_grace=0.1,
                 connect_timeout=2.0, read_timeout=20.0).validate()
    srv = ServerThread(create_app(s)).start()
    yield srv
    srv.stop()


@pytest.fixture(scope="module")
def docutranslate(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("dt_tmp")
    port = free_port()
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env.update(TMPDIR=str(tmp), NO_PROXY="*", DOCUTRANSLATE_TEMP_CLEANUP_AGE_HOURS="0.01")
    proc = subprocess.Popen([DT_BIN, "-i", "-p", str(port)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if httpx.get(url + "/service/meta", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.3)
    else:
        proc.kill()
        pytest.skip("DocuTranslate did not start")
    proc.url, proc.tmp = url, tmp
    yield proc
    proc.terminate()
    proc.wait(10)


@pytest.fixture
def ia(gateway, docutranslate, ollama):
    ollama.delay = ollama.doc_delay = 0
    ollama.prompts.clear()
    ollama.doc_prompts.clear()
    ollama.doc_models.clear()
    ollama.doc_answer = None
    ollama.calls.clear()
    text_link = text_adapter.GatewayLink(gateway.url, IA, queue_timeout=60)
    doc_link = text_adapter.GatewayLink(gateway.url, DT, queue_timeout=60)
    adapter = DocuTranslateAdapter(DocuTranslateConfig.from_mapping({
        "base_url": docutranslate.url, "llm_base_url": gateway.url + "/v1",
        "model": MODEL, "formats": ["docx", "xlsx", "pptx"], "llm_timeout": 30, "llm_retry": 0,
        "result_ttl": 60}),
        llm_check=lambda: doc_link.leads_here(gateway.url + "/v1"))
    cfg = {"base_url": "http://127.0.0.1:9/v1", "model": MODEL, "llm_timeout": 20, "retry": 1}
    with patch.dict(server.CFG, cfg), \
            patch.object(server, "_GATEWAY", text_link), \
            patch.object(server, "_GATEWAY_CONFIGURED", True), \
            patch.object(server, "_DOC_ADAPTER", adapter), \
            patch.object(server, "_DOC_GATEWAY", doc_link), \
            patch.object(server, "_DOC_POLL", 0.2), \
            patch.object(server._llm, "request", side_effect=AssertionError("local queue")), \
            patch.object(server._llm, "slot", side_effect=AssertionError("local slot")), \
            patch.dict("os.environ", {"INTERPRES_TEXT_ENGINE": ""}):
        srv = ServerThread(server.app).start()
        srv.adapter, srv.doc_link = adapter, doc_link
        yield srv
        srv.stop()
    assert wait_until(lambda: not leftovers(docutranslate), 10), leftovers(docutranslate)


def session(srv) -> httpx.Client:
    c = httpx.Client(base_url=srv.url, timeout=60)
    c.get("/limits")
    return c


def leftovers(dt) -> list:
    return [p.name for p in dt.tmp.iterdir() if p.name.startswith("docutranslate_")]


def wait_until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class Stream:
    """One streamed request (text or document) in a background thread."""

    def __init__(self, client, *, text=None, doc=None, name="test.docx", **form):
        self.client = client
        self.events: list[dict] = []
        self.finished_at = None
        if text is not None:
            self.args = dict(method="POST", url="/translate", json={
                "text": text, "lang_from": "English", "lang_to": "Ukrainian"})
        else:
            self.args = dict(method="POST", url="/translate-file",
                             files={"file": (name, doc, DOCX)},
                             data={"lang_from": "English", "lang_to": "Ukrainian", **form})
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        with self.client.stream(**self.args) as resp:
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    self.events.append(json.loads(line[6:]))
        self.finished_at = time.monotonic()

    def wait_for(self, pred, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(pred(e) for e in list(self.events)):
                return True
            time.sleep(0.02)
        return False

    @property
    def id(self):
        assert self.wait_for(lambda e: e["type"] == "id")
        return next(e["text"] for e in self.events if e["type"] == "id")

    def join(self, timeout=60.0):
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "request did not finish"
        return self

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]


def gw_job(gateway, token, job):
    return httpx.get(f"{gateway.url}/gateway/v1/jobs/{job}",
                     headers={"Authorization": "Bearer " + token}, timeout=5).json()


def doc_text(data: bytes) -> str:
    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs]
    for t in doc.tables:
        parts += [c.text for row in t.rows for c in row.cells]
    return "\n".join(parts)


# ── tests ───────────────────────────────────────────────────────────────────
def test_document_through_web_ui_and_gateway(ia, ollama, docutranslate):
    client = session(ia)
    run = Stream(client, doc=short_docx()).join()
    assert not run.of("error"), run.events
    dl = run.of("download")[0]
    assert dl["filename"] == "test_uk.docx"
    resp = client.get(dl["url"])
    assert resp.status_code == 200
    text = doc_text(resp.content)
    assert "[UK]" in text and "1 234" in text and "DN 300" in text
    # the administrator sees the size and the time in the queue of the gateway
    assert wait_until(lambda: (server.get_recent_stats(1) or [{}])[0].get("size_bytes") == len(short_docx()), 5)
    assert isinstance(server.get_recent_stats(1)[0]["waited_ms"], int)
    # Word must not check the translation with the dictionary of the source
    runs = [r for p in Document(io.BytesIO(resp.content)).paragraphs for r in p.runs
            if "[UK]" in r.text]
    assert runs and all('<w:lang w:val="uk-UA"' in r._r.xml for r in runs)
    assert run.events[-1]["type"] == "done"
    assert ollama.doc_prompts, "DocuTranslate did not call the model through the gateway"
    for h in ollama.headers:
        assert "authorization" not in h
    # internal ids never reach the browser
    body = json.dumps(run.events)
    assert "docutranslate" not in body.lower() and docutranslate.url not in body
    assert wait_until(lambda: not leftovers(docutranslate), 5)
    assert ia.adapter.active_jobs() == 0


def test_text_and_document_share_one_fair_queue(ia, ollama):
    ollama.doc_delay = 0.25
    doc = Stream(session(ia), doc=long_docx(30))
    assert wait_until(lambda: ollama.doc_prompts, 30)
    text = Stream(session(ia), text="Short text.")
    text.join(60)
    assert text.of("result"), text.events
    doc.join(120)
    assert doc.of("download"), doc.events
    assert text.finished_at < doc.finished_at, "text waited for the whole document"
    calls = sorted(ollama.calls, key=lambda c: c[1])
    # one slot: model calls never overlap
    assert all(a[2] <= b[1] + 0.05 for a, b in zip(calls, calls[1:]))
    # the text call ran between two document calls
    i = next(n for n, c in enumerate(calls) if c[0] == "/api/chat")
    assert 0 < i < len(calls) - 1
    assert calls[i - 1][0] == calls[i + 1][0] == "/v1/chat/completions"


def test_cancel_active_document(ia, gateway, ollama, docutranslate):
    ollama.doc_delay = 0.5
    client = session(ia)
    run = Stream(client, doc=long_docx(30))
    assert wait_until(lambda: ollama.doc_prompts, 30)
    started = time.monotonic()
    assert client.post(f"/stop/{run.id}").status_code == 200
    run.join(20)
    assert time.monotonic() - started < 10
    assert not run.of("download")
    assert run.events[-1]["type"] == "done"
    assert wait_until(lambda: gw_job(gateway, DT, run.id)["state"] == "cancelled", 5)
    assert wait_until(lambda: ollama.active == 0, 5)
    assert wait_until(lambda: not leftovers(docutranslate), 10)
    assert wait_until(lambda: ia.adapter.active_jobs() == 0, 10)


def test_administrator_cancels_jobs_of_others(ia, gateway, ollama):
    ollama.doc_delay = 0.5
    client = session(ia)
    doc = Stream(client, doc=long_docx(30))
    assert wait_until(lambda: ollama.doc_prompts, 30)
    text = Stream(client, text="Short text.")
    assert wait_until(lambda: gw_job(gateway, IA, text.id)["state"] == "waiting", 10)
    with patch.object(server, "_ip", lambda request: "192.0.2.9"):
        jobs = json.loads(server.admin_jobs().body)["jobs"]
        assert [(j["id"], j["format"], j["state"]) for j in jobs] == \
            [(doc.id, "docx", "running"), (text.id, None, "waiting")]
        assert jobs[1]["ahead"] >= 1 and jobs[1]["waited_ms"] > 0
        for job in (text, doc):
            assert server.admin_cancel_job(job.id, None).status_code == 200
    for job in (text, doc):
        job.join(20)
        assert [e["text"] for e in job.of("error")] == ["Переклад скасував адміністратор."], job.events
        assert job.events[-1]["type"] == "done" and not job.of("download") and not job.of("result")
    assert wait_until(lambda: ollama.active == 0, 5)
    assert wait_until(lambda: len(server._active) == 0, 5)
    assert wait_until(lambda: [r["status"] for r in server.get_recent_stats(2)] == ["stopped"] * 2, 5)


def test_cancel_queued_document(ia, gateway, ollama):
    ollama.delay = 0.05
    text = Stream(session(ia), text="SLOW long text that holds the only GPU slot. " * 3)
    assert text.wait_for(lambda e: e["type"] == "partial")
    client = session(ia)
    doc = Stream(client, doc=short_docx())
    assert wait_until(lambda: gw_job(gateway, DT, doc.id)["state"] == "waiting", 20)
    progress = client.get(f"/jobs/{doc.id}/progress").json()
    assert progress["state"] == "waiting" and progress["ahead"] >= 1
    assert client.post(f"/stop/{doc.id}").status_code == 200
    doc.join(20)
    assert not doc.of("download")
    text.join(60)
    assert text.of("result")
    assert not ollama.doc_prompts, "a cancelled queued call reached the model"


def test_disconnect_cancels_document(ia, gateway, ollama, docutranslate):
    # slow and long enough (about 8 model calls) that the document cannot
    # finish before the server notices
    ollama.doc_delay = 3.0
    client = session(ia)
    request_id = None
    with client.stream("POST", "/translate-file",
                       files={"file": ("x.docx", long_docx(120), DOCX)},
                       data={"lang_to": "Ukrainian"}) as resp:
        for line in resp.iter_lines():
            if line.startswith("data: "):
                evt = json.loads(line[6:])
                if evt["type"] == "id":
                    request_id = evt["text"]
                if evt["type"] == "progress" and ollama.doc_prompts:
                    break                      # tab closed
    assert wait_until(lambda: gw_job(gateway, DT, request_id)["state"] == "cancelled", 15)
    assert wait_until(lambda: ia.adapter.active_jobs() == 0, 15)
    assert wait_until(lambda: not leftovers(docutranslate), 15)
    assert len(ollama.doc_prompts) <= 4, "the rest of the document was still translated"


def test_foreign_job_id(ia, ollama):
    ollama.doc_delay = 0.3
    alice, bob = session(ia), session(ia)
    run = Stream(alice, doc=short_docx())
    rid = run.id
    assert bob.post(f"/stop/{rid}").status_code == 404
    assert bob.get(f"/jobs/{rid}/progress").status_code == 404
    run.join(60)
    url = run.of("download")[0]["url"]
    assert bob.get(url).status_code == 404
    assert alice.get(url).status_code == 200


def test_docutranslate_down(ia):
    dead = DocuTranslateAdapter(DocuTranslateConfig.from_mapping({
        "base_url": f"http://127.0.0.1:{free_port()}", "llm_base_url": "http://127.0.0.1:9/v1",
        "formats": ["docx"], "retries": 0}))
    with patch.object(server, "_DOC_ADAPTER", dead):
        run = Stream(session(ia), doc=short_docx()).join()
    err = run.of("error")[0]["text"]
    assert "недоступний" in err and "127.0.0.1" not in err
    assert run.events[-1]["type"] == "done"


def test_model_backend_down(ia, docutranslate):
    """The gateway cannot be reached by DocuTranslate: user-safe error, no files."""
    broken = DocuTranslateAdapter(DocuTranslateConfig.from_mapping({
        "base_url": docutranslate.url, "llm_base_url": f"http://127.0.0.1:{free_port()}/v1",
        "formats": ["docx"], "llm_timeout": 3, "llm_retry": 0}))
    with patch.object(server, "_DOC_ADAPTER", broken):
        run = Stream(session(ia), doc=short_docx()).join(120)
    assert not run.of("download")
    errors = run.of("error")
    # DocuTranslate itself reports "completed" with the source text kept; the
    # adapter must not hand that out as a translation
    assert errors and "не переклала" in errors[0]["text"]
    assert "http" not in errors[0]["text"]
    assert wait_until(lambda: not leftovers(docutranslate), 10)


def test_unsupported_format_keeps_legacy_path(ia):
    assert server._doc_engine_for("pdf") is None
    assert server._doc_engine_for("docx") is ia.adapter


# ── lost and changed content, model and glossary (PR 24) ────────────────────
OTHER = "hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0"
ITEMS = [f"W-{n:03}. Check valve {n} and record the result in the log." for n in range(40, 50)]
GAP = "The minimum wall thickness is 5.75 mm."


def items_docx() -> bytes:
    doc = Document()
    for text in [*ITEMS, GAP]:
        doc.add_paragraph(text)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def spoiled(prompt):
    """What Hy-MT3 did in the laboratory: every id is there, so DocuTranslate
    sees nothing wrong."""
    data = json.loads(re.search(r"<input>\s*```json\s*\n(.*)\n```\s*</input>", prompt, re.S)[1])
    out = {k: "[UK] " + v.replace("5.75", "6.00") for k, v in data.items()}
    for k, v in data.items():
        if v.startswith("W-046"):
            out[k] = "Вимоги до персоналу"
    return json.dumps([{"id": k, "t": v} for k, v in out.items()], ensure_ascii=False), "stop"


def test_lost_item_and_changed_number_are_not_a_success(ia, ollama):
    ollama.doc_answer = spoiled
    client = session(ia)
    with patch.object(server, "log_stat") as stat:
        run = Stream(client, doc=items_docx()).join()
    assert not run.of("error"), run.events
    dl = run.of("download")[0]
    assert dl["status"] == "partial"
    said = " ".join(e["text"] for e in run.of("log") if e.get("level") == "partial")
    assert "W-046" in said and "5.75 → 6.00" in said
    text = doc_text(client.get(dl["url"]).content)
    assert ITEMS[6] in text and GAP in text and "Вимоги" not in text and "6.00" not in text
    assert "[UK] W-045" in text and "[UK] W-047" in text
    assert (stat.call_args.kwargs["status"], stat.call_args.kwargs["error"]) == \
        ("error", "doc_needs_review")


def test_cut_answer_that_the_engine_does_not_count(ia, ollama):
    """1.7.11 keeps the source text and reports no unresolved error."""
    answers = iter([('[{"id": "0", "t": "[UK] W-040', "length"), ("no json at all", "stop")])
    ollama.doc_answer = lambda prompt: next(answers)
    run = Stream(session(ia), doc=items_docx()).join()
    assert run.of("download"), run.events
    assert run.of("download")[0]["status"] == "partial", run.events


def test_model_changes_without_restart_and_active_job_keeps_its_own(ia, ollama):
    ollama.doc_delay = 0.5
    text = "Close the isolation valve before the inspection. " * 60       # several calls
    doc = Document()
    for n in range(6):
        doc.add_paragraph(f"Part {n}. {text}")
    buf = io.BytesIO()
    doc.save(buf)
    first = Stream(session(ia), doc=buf.getvalue())
    assert wait_until(lambda: ollama.doc_models, 20)
    config = {k: server.CFG.get(k, server.DEFAULTS[k]) for k in server.ConfigUpdate.model_fields}
    with patch.object(server, "save_config"), patch.object(server, "CFG", dict(server.CFG)):
        polyglot = server.CFG.get("polyglot_model")
        server._apply_settings(server.ConfigUpdate(**{**config, "model": OTHER}).model_dump())
        assert server.CFG.get("polyglot_model") == polyglot
        seen = len(ollama.doc_models)
        first.join()
        assert first.of("download"), first.events
        assert len(ollama.doc_models) > seen and set(ollama.doc_models) == {MODEL}
        ollama.doc_delay = 0
        ollama.doc_models.clear()
        assert Stream(session(ia), doc=short_docx()).join().of("download")
        assert set(ollama.doc_models) == {OTHER}


def test_native_glossary_gets_only_the_terms_of_the_document(ia, ollama):
    doc = Document()
    doc.add_paragraph("The MSIV closes independently of the spent fuel pool.")
    buf = io.BytesIO()
    doc.save(buf)
    assert Stream(session(ia), doc=buf.getvalue()).join().of("download")
    prompt = ollama.doc_prompts[0]
    assert "msiv=>головний паровий відсічний клапан" in prompt
    assert "spent fuel pool=>" in prompt
    assert "feedwater=>" not in prompt and "nde=>" not in prompt
    ollama.doc_prompts.clear()
    with patch.dict("os.environ", {"INTERPRES_DOCUTRANSLATE_GLOSSARY": "0"}):
        assert Stream(session(ia), doc=buf.getvalue()).join().of("download")
    assert "=>" not in ollama.doc_prompts[0]
    # the switch on the page: for one document
    ollama.doc_prompts.clear()
    assert Stream(session(ia), doc=buf.getvalue(), use_glossary="false").join().of("download")
    assert "=>" not in ollama.doc_prompts[0]


def test_queue_position_of_a_built_in_engine(ia, ollama, monkeypatch):
    """TXT and PDF wait at the gateway too, and the user sees it."""
    # as at a start with the gateway: the local scheduler never makes one wait
    monkeypatch.setattr(server, "_llm", server.LLMScheduler(slots=1_000_000))
    ollama.delay = 0.05
    text = Stream(session(ia), text="SLOW long text that holds the only GPU slot. " * 3)
    assert text.wait_for(lambda e: e["type"] == "partial")
    client = session(ia)
    doc = Stream(client, doc=b"Close the valve.", name="note.txt")
    progress = lambda: client.get(f"/jobs/{doc.id}/progress").json()
    assert wait_until(lambda: progress().get("state") == "waiting", 10), progress()
    assert progress()["ahead"] >= 1
    first = progress()
    time.sleep(1)
    second = progress()
    assert second["state"] == "waiting", "the text ended too early"
    assert second["waited_ms"] - first["waited_ms"] >= 900
    assert second["worked_ms"] - first["worked_ms"] <= 50, (first, second)
    text.join(60)
    done = doc.join(20).of("download")[0]
    assert done["status"] == "unchecked"             # nobody looked for lost content
    assert done["waited_ms"] >= second["waited_ms"]
    assert done["waited_ms"] + done["worked_ms"] == done["total_ms"]


def test_glossary_direction_and_priority():
    custom = [server.glossary_mod.Entry("MSIV", "ГПВК")]
    with patch.object(server, "_custom_glossary_entries", return_value=custom):
        assert server._doc_glossary("English", "Ukrainian")["msiv"] == "ГПВК"
        assert server._doc_glossary("auto", "Ukrainian")["msiv"] == "ГПВК"
        assert server._doc_glossary("Ukrainian", "English")["гпвк"] == "MSIV"
    assert server._doc_glossary("English", "German") == {}
