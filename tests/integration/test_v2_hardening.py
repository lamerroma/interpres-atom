"""Regression tests for the v2 hardening of PR #15 (synthetic data only).

1. DocuTranslate requested but unusable -> its formats are refused, never
   silently sent to the v1 engine (fail closed).
2. With the gateway configured, the v1 engines send every model call
   through it (one GPU queue); a misconfigured gateway fails closed.
3. Result and preview RAM quotas also on the DocuTranslate path.
4. The DocuTranslate path stores only sanitised preview HTML, served with
   the restrictive CSP.
(5. Completion statistics: tests/test_docutranslate_adapter.py,
    CompletionVerificationTests.)
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import docx
import httpx
import pytest
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from fastapi.testclient import TestClient

import text_adapter
import translate_server as server
from adapters.base import JobResult, JobState, JobStatus
from ollama_gateway.app import create_app
from ollama_gateway.config import Client, Settings
from session_store import ResultStore
from tests.gateway.servers import ServerThread
from tests.integration.fake_ollama import FakeOllama

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
IA = "ia-token-0123456789abcdef"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def sse(body: str) -> list[dict]:
    return [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ")]


def make_docx(js_link: bool = False, paragraphs: int = 1) -> bytes:
    d = docx.Document()
    for i in range(paragraphs):
        d.add_paragraph(f"Pump P-{i:02d} delivers 12.5 m3/h <script>alert(1)</script>")
    if js_link:
        p = d.add_paragraph()
        rid = p.part.relate_to("javascript:alert(1)", RT.HYPERLINK, is_external=True)
        link = OxmlElement("w:hyperlink")
        link.set(qn("r:id"), rid)
        run = OxmlElement("w:r")
        text = OxmlElement("w:t")
        text.text = "click"
        run.append(text)
        link.append(run)
        p._p.append(link)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


class FakeDocAdapter:
    """Stands in for DocuTranslate: finishes at once with ``result``."""

    def __init__(self, result: bytes):
        self.result_bytes = result
        self.cfg = type("Cfg", (), {"formats": ("docx",)})()
        self.released = []

    def start(self, data, filename, options=None, *, llm_api_key=None, model=None):
        return "job1"

    def status(self, job_id):
        return JobStatus(JobState.SUCCEEDED, progress=100, result_ready=True)

    def result(self, job_id):
        return JobResult(self.result_bytes, DOCX, "doc_uk.docx")

    def cancel(self, job_id):
        pass

    def release(self, job_id):
        self.released.append(job_id)

    def sweep(self):
        return 0


@pytest.fixture
def client():
    c = TestClient(server.app)
    c.get("/limits")
    return c


def upload(client, data=None, name="a.docx"):
    resp = client.post("/translate-file", files={"file": (name, data or make_docx(), DOCX)},
                       data={"lang_to": "Ukrainian"})
    return resp, sse(resp.text)


# ── 1. fail closed ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("env,gateway,refused", [
    ({"INTERPRES_DOC_ENGINE": "docutranslate"}, False, {"docx"}),
    ({"INTERPRES_DOC_ENGINE": "docutranslate", "INTERPRES_DOCUTRANSLATE_FORMATS": "docx,xlsx"},
     False, {"docx", "xlsx"}),
    ({"INTERPRES_DOC_ENGINE": "docutranslte"}, True, {"docx", "xlsx", "pptx"}),
    ({"INTERPRES_DOC_ENGINE": "docutranslate", "INTERPRES_DOCUTRANSLATE_FORMATS": "docx,pdf"},
     True, {"docx", "xlsx", "pptx"}),
    ({"INTERPRES_DOC_ENGINE": "docutranslate",
      "INTERPRES_GATEWAY_DOC_TOKEN_FILE": "/nonexistent/token"}, True, {"docx"}),
    ({"INTERPRES_DOC_ENGINE": "docutranslate", "INTERPRES_GATEWAY_DOC_TOKEN": "short"},
     True, {"docx"}),
])
def test_unusable_doc_engine_refuses_its_formats(env, gateway, refused):
    link = text_adapter.GatewayLink("http://127.0.0.1:9", IA) if gateway else None
    clean = {k: v for k, v in os.environ.items() if not k.startswith("INTERPRES_DOC")
             and not k.startswith("INTERPRES_GATEWAY_DOC")}
    with patch.dict(os.environ, {**clean, **env}, clear=True), \
            patch.object(server, "_GATEWAY", link):
        adapter, _, blocked = server._load_doc_engine()
    assert adapter is None
    assert blocked == refused


def test_legacy_value_and_unset_keep_v1_engine():
    for value in ("", "legacy"):
        with patch.dict(os.environ, {"INTERPRES_DOC_ENGINE": value}):
            assert server._load_doc_engine() == (None, None, frozenset())


def test_refused_format_is_not_sent_to_v1_engine(client):
    with patch.object(server, "_DOC_ADAPTER", None), \
            patch.object(server, "_DOC_REFUSED", frozenset({"docx"})), \
            patch.object(server, "translate_docx_bytes",
                         side_effect=AssertionError("fell back to the v1 engine")):
        resp, events = upload(client)
    assert resp.status_code == 503
    assert "налаштовано неповністю" in events[0]["text"]
    assert events[-1]["type"] == "done"
    assert not any(e["type"] == "download" for e in events)
    assert server.get_recent_stats(1)[0]["error"] == "doc_engine_not_configured"


# ── 2. one GPU queue for the v1 engines ─────────────────────────────────────
@pytest.fixture(scope="module")
def ollama():
    srv = FakeOllama().start()
    yield srv
    srv.stop()


@pytest.fixture
def gateway(ollama):
    ollama.prompts.clear()
    ollama.headers.clear()
    ollama.delay = 0
    s = Settings(ollama_url=ollama.url, clients=(Client("interpres", IA, ("text", "file")),),
                 gpu_metrics="off", status_cache_seconds=0, abort_grace=0.1,
                 connect_timeout=2.0, read_timeout=10.0).validate()
    srv = ServerThread(create_app(s)).start()
    yield srv
    srv.stop()


@pytest.fixture
def v1_via_gateway(gateway):
    link = text_adapter.GatewayLink(gateway.url, IA, queue_timeout=30)
    seen = []
    real = link.credentials

    def spy(owner, job, kind="text"):
        seen.append(kind)
        return real(owner, job, kind)

    cfg = {"base_url": "http://127.0.0.1:9/v1",   # direct Ollama must never be used
           "model": "rinex20/translategemma3:12b", "llm_timeout": 10, "retry": 1}
    with patch.dict(server.CFG, cfg), \
            patch.object(server, "_GATEWAY", link), \
            patch.object(server, "_GATEWAY_CONFIGURED", True), \
            patch.object(server, "_DOC_ADAPTER", None), \
            patch.object(server, "_DOC_REFUSED", frozenset()), \
            patch.object(link, "credentials", side_effect=spy), \
            patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": "legacy"}):
        link.kinds = seen
        yield link


def test_v1_text_goes_through_gateway(client, v1_via_gateway, ollama):
    resp = client.post("/translate", json={"text": "Hello world.", "lang_from": "English",
                                           "lang_to": "Ukrainian"})
    events = sse(resp.text)
    assert any(e["type"] == "result" for e in events), events
    assert ollama.prompts, "the v1 text path did not reach the model through the gateway"
    assert "text" in v1_via_gateway.kinds
    assert all("authorization" not in h for h in ollama.headers)


def test_v1_document_goes_through_gateway_as_file(client, v1_via_gateway, ollama):
    resp, events = upload(client, make_docx(paragraphs=2))
    assert any(e["type"] == "download" for e in events), events
    assert ollama.prompts
    assert v1_via_gateway.kinds and set(v1_via_gateway.kinds) == {"file"}


def test_stop_v1_job_cancels_it_at_gateway(gateway, v1_via_gateway, ollama):
    ollama.delay = 0.05
    srv = ServerThread(server.app).start()
    try:
        c = httpx.Client(base_url=srv.url, timeout=30)
        c.get("/limits")
        events: list[dict] = []

        def run():
            with c.stream("POST", "/translate", json={
                    "text": "A long sentence to translate slowly. " * 4,
                    "lang_from": "English", "lang_to": "Ukrainian"}) as r:
                for line in r.iter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[6:]))

        t = threading.Thread(target=run, daemon=True)
        t.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (ollama.active and events):
            time.sleep(0.02)
        rid = next(e["text"] for e in events if e["type"] == "id")
        assert c.post(f"/stop/{rid}").status_code == 200
        deadline = time.monotonic() + 5
        state = None
        while time.monotonic() < deadline:
            state = httpx.get(f"{gateway.url}/gateway/v1/jobs/{rid}",
                              headers={"Authorization": "Bearer " + IA}).json()["state"]
            if state == "cancelled":
                break
            time.sleep(0.05)
        assert state == "cancelled"
        t.join(10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ollama.active:
            time.sleep(0.05)
        assert ollama.active == 0
    finally:
        srv.stop()


def test_misconfigured_gateway_fails_closed_for_v1(client, ollama):
    with patch.dict(server.CFG, {"base_url": ollama.url + "/v1", "retry": 1}), \
            patch.object(server, "_GATEWAY", None), \
            patch.object(server, "_GATEWAY_CONFIGURED", True), \
            patch.dict(os.environ, {"INTERPRES_TEXT_ENGINE": "legacy"}):
        ollama.prompts.clear()
        resp = client.post("/translate", json={"text": "Hello.", "lang_from": "English",
                                               "lang_to": "Ukrainian"})
    assert not any(e["type"] == "result" for e in sse(resp.text))
    assert not ollama.prompts, "called Ollama directly despite the gateway setting"


def test_gateway_mode_has_no_local_queue(tmp_path):
    """With INTERPRES_GATEWAY_URL the local scheduler never makes a job wait."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
               INTERPRES_STATS_DB=str(tmp_path / "s.db"),
               INTERPRES_CONFIG_FILE=str(tmp_path / "c.json"),
               INTERPRES_GATEWAY_URL="http://127.0.0.1:9", INTERPRES_GATEWAY_TOKEN=IA)
    code = ("import translate_server as s\n"
            "assert not s._LOCAL_LLM_QUEUE and s._llm.slots >= 1000\n"
            "jobs = [object() for _ in range(50)]\n"
            "slots = [s._llm.slot(j) for j in jobs]\n"
            "[x.__enter__() for x in slots]\n"
            "print('ok')\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and "ok" in out.stdout, out.stderr[-1500:]


# ── 3 + 4. DocuTranslate path: quotas and safe preview ──────────────────────
@pytest.fixture
def doc_path():
    link = text_adapter.GatewayLink("http://127.0.0.1:9", IA)
    adapter = FakeDocAdapter(make_docx(js_link=True))
    with patch.object(server, "_DOC_ADAPTER", adapter), \
            patch.object(server, "_DOC_GATEWAY", link), \
            patch.object(server, "_DOC_POLL", 0.01):
        yield adapter


def test_docutranslate_preview_is_sanitised_and_locked_down(client, doc_path):
    resp, events = upload(client)
    preview = next(e for e in events if e["type"] == "preview")
    page = client.get(preview["url"])
    assert page.status_code == 200
    body = page.text.lower()
    assert "javascript:" not in body and "<script" not in body
    assert "click" in body                                   # link text kept
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "sandbox" in csp and "script" not in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert doc_path.released == ["job1"]


def test_docutranslate_result_over_quota_is_refused(client, doc_path):
    tiny = ResultStore(ttl_seconds=60, max_total_bytes=1024, max_owner_bytes=1024,
                       max_owner_items=5)
    with patch.object(server, "_results", tiny):
        resp, events = upload(client)
    assert not any(e["type"] == "download" for e in events)
    assert any(e["type"] == "error" for e in events)
    assert len(tiny) == 0 and tiny.total_bytes() == 0
    assert server.get_recent_stats(1)[0]["error"] == "result_quota"
    assert doc_path.released == ["job1"]               # engine side cleaned too


def test_docutranslate_preview_counts_against_quota(client, doc_path):
    size = len(doc_path.result_bytes)
    store = ResultStore(ttl_seconds=60, max_total_bytes=size + 10,
                        max_owner_bytes=size + 10, max_owner_items=5)
    with patch.object(server, "_results", store):
        resp, events = upload(client)
        assert any(e["type"] == "download" for e in events)
        assert not any(e["type"] == "preview" for e in events)   # did not fit
        assert store.total_bytes() <= size + 10


def test_docutranslate_per_user_count_quota(client, doc_path):
    store = ResultStore(ttl_seconds=60, max_total_bytes=10**8, max_owner_bytes=10**8,
                        max_owner_items=2)
    other = TestClient(server.app)
    other.get("/limits")
    with patch.object(server, "_results", store):
        theirs = next(e for e in upload(other)[1] if e["type"] == "download")["url"]
        urls = [next(e for e in upload(client)[1] if e["type"] == "download")["url"]
                for _ in range(3)]
        assert client.get(urls[0]).status_code == 404     # own oldest dropped
        assert client.get(urls[2]).status_code == 200
        assert other.get(theirs).status_code == 200       # other user untouched
