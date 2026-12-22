"""The LLM address given to DocuTranslate must lead to the same gateway.

``INTERPRES_DOCUTRANSLATE_LLM_URL`` is set by hand when DocuTranslate runs on
another LXC/VM.  A wrong address must stop the documents, not send them
around the shared queue; another address of the same gateway must work.
Real gateway processes on 127.0.0.1, no DocuTranslate and no model needed.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import text_adapter
import translate_server as server
from adapters.docutranslate import DocuTranslateAdapter, DocuTranslateConfig
from ollama_gateway.app import create_app
from ollama_gateway.client import IDENTITY_PATH, identity_request
from ollama_gateway.config import Client, Settings
from tests.gateway.servers import ServerThread, free_port
from tests.integration.fake_ollama import FakeOllama
from tests.integration.synthetic_docs import short_docx

IA, DT = "ia-token-0123456789abcdef", "dt-token-0123456789abcdef"


@pytest.fixture(scope="module")
def ollama():
    srv = FakeOllama().start()
    yield srv
    srv.stop()


def start_gateway(ollama):
    return ServerThread(create_app(Settings(
        ollama_url=ollama.url, gpu_metrics="off",
        clients=(Client("interpres", IA, ("text",)), Client("docutranslate", DT, ("file",))),
    ).validate())).start()


@pytest.fixture(scope="module")
def gateway(ollama):
    srv = start_gateway(ollama)
    yield srv
    srv.stop()


@pytest.fixture
def link(gateway):
    return text_adapter.GatewayLink(gateway.url, DT)


class Recorder:
    """An HTTP server that is not the gateway; keeps what it was sent."""

    def __init__(self, answer=b"{}"):
        seen = self.seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                self.send_response(200)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)
            do_POST = do_GET

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def test_own_address_and_another_address_of_the_same_gateway(link, gateway):
    assert link.leads_here(gateway.url + "/v1")
    assert link.leads_here(gateway.url + "/v1/")
    other = gateway.url.replace("127.0.0.1", "localhost")     # e.g. its name on another LXC
    assert other != gateway.url
    assert link.leads_here(other + "/v1")


def test_ollama_itself_is_refused(link, ollama):
    assert not link.leads_here(ollama.url + "/v1")


def test_another_gateway_in_front_of_the_same_ollama_is_refused(link, ollama):
    """Same tokens, same GPU, but a second queue."""
    second = start_gateway(ollama)
    try:
        assert not link.leads_here(second.url + "/v1")
    finally:
        second.stop()


@pytest.mark.parametrize("url", ["", "ftp://x/v1", "http://127.0.0.1:1/v1", "http:///v1",
                                 "http://user:pw@127.0.0.1/v1", "http://127.0.0.1:x/v1"])
def test_bad_or_dead_addresses_are_refused(link, url):
    assert not link.leads_here(url)


def test_address_without_v1_is_refused(link, gateway):
    assert not link.leads_here(gateway.url)


def test_unknown_host_never_sees_the_token(link):
    fake = Recorder(json.dumps({"instance": "abc", "proof": "0" * 64}).encode())
    try:
        assert not link.leads_here(fake.url + "/v1")
        assert [p for p, _ in fake.seen] == [IDENTITY_PATH]
        assert DT not in json.dumps(fake.seen)
        assert "authorization" not in fake.seen[0][1]
    finally:
        fake.close()


def test_identity_endpoint_needs_a_proof(gateway):
    nonce = "ab" * 16
    good = identity_request(DT, nonce)
    assert httpx.get(gateway.url + IDENTITY_PATH, headers=good).status_code == 200
    for headers in ({}, identity_request("x" * 24, nonce), {**good, "X-Interpres-Nonce": "cd" * 16},
                    {**good, "X-Interpres-Nonce": "short"}):
        assert httpx.get(gateway.url + IDENTITY_PATH, headers=headers).status_code == 401


def load_engine(gateway, llm_url):
    env = {"INTERPRES_DOC_ENGINE": "docutranslate", "INTERPRES_GATEWAY_DOC_TOKEN": DT,
           "INTERPRES_DOCUTRANSLATE_FORMATS": "docx,xlsx,pptx"}
    if llm_url is not None:
        env["INTERPRES_DOCUTRANSLATE_LLM_URL"] = llm_url
    with patch.dict("os.environ", env), \
            patch.object(server, "_GATEWAY", text_adapter.GatewayLink(gateway.url, IA)):
        return server._load_doc_engine()


def test_hand_set_ollama_address_stops_the_document(gateway, ollama):
    """End to end: the file reaches neither DocuTranslate nor the model."""
    adapter, link, refused = load_engine(gateway, ollama.url + "/v1")
    assert adapter is not None and not refused
    dt = Recorder()
    adapter.cfg.base_url = dt.url
    try:
        with patch.object(server, "_DOC_ADAPTER", adapter), \
                patch.object(server, "_DOC_GATEWAY", link):
            client = TestClient(server.app)
            client.get("/limits")
            resp = client.post("/translate-file", data={"lang_to": "Ukrainian"},
                               files={"file": ("a.docx", short_docx())})
    finally:
        dt.close()
    events = [json.loads(x[6:]) for x in resp.text.splitlines() if x.startswith("data: ")]
    error = next(e["text"] for e in events if e["type"] == "error")
    assert "адміністратора" in error and "127.0.0.1" not in error
    assert not [e for e in events if e["type"] == "download"]
    assert dt.seen == [] and ollama.doc_prompts == []


# ── the main address (INTERPRES_GATEWAY_URL) ────────────────────────────────
def test_main_address_must_prove_itself(ollama, gateway):
    """PR #17 audit: the address of the link itself was taken on trust."""
    assert text_adapter.GatewayLink(gateway.url, DT).verified()
    for url, problem in ((ollama.url, "identity"),
                         (f"http://127.0.0.1:{free_port()}", "unreachable")):
        link = text_adapter.GatewayLink(url, DT)
        assert not link.leads_here(url + "/v1") and link.problem() == problem
    wrong_token = text_adapter.GatewayLink(gateway.url, "y" * 24)
    assert wrong_token.problem() == "identity"
    assert not wrong_token.leads_here(gateway.url + "/v1")


def test_job_api_of_a_stranger_never_sees_the_token():
    fake = Recorder()
    try:
        link = text_adapter.GatewayLink(fake.url, DT)
        assert link.cancel("job") is None and link.job_state("job") is None
        assert {p for p, _ in fake.seen} == {IDENTITY_PATH} and DT not in json.dumps(fake.seen)
    finally:
        fake.close()


def test_confirmation_is_repeated(gateway):
    link = text_adapter.GatewayLink(gateway.url, DT)
    calls = []
    ask = link._ask
    with patch.object(link, "_ask", side_effect=lambda base: calls.append(base) or ask(base)):
        assert link.verified() and link.verified()
        assert len(calls) == 1                         # not before every model call
        link._verified_until = 0
        link.base_url = "http://127.0.0.1:1"           # it is gone meanwhile
        assert not link.verified() and not link.verified()
        assert len(calls) == 3                         # a failure is not remembered


@pytest.mark.parametrize("kind", ["text", "legacy text", "txt file", "docx"])
def test_main_address_of_ollama_stops_every_kind_of_work(ollama, kind):
    """INTERPRES_GATEWAY_URL set to Ollama itself: Ollama has no tokens and
    would simply answer, past the shared queue."""
    ollama.prompts.clear()
    ollama.doc_prompts.clear()
    spy = Recorder()
    link = text_adapter.GatewayLink(ollama.url, IA)
    adapter = DocuTranslateAdapter(
        DocuTranslateConfig.from_mapping({"base_url": spy.url, "llm_base_url": ollama.url + "/v1"}),
        llm_check=lambda: link.leads_here(ollama.url + "/v1"))
    env = {"INTERPRES_TEXT_ENGINE": "legacy" if kind == "legacy text" else ""}
    try:
        with patch.object(server, "_GATEWAY", link), patch.dict("os.environ", env), \
                patch.dict(server.CFG, {"retry": 0, "llm_timeout": 5}), \
                patch.object(server, "_GATEWAY_CONFIGURED", True), \
                patch.object(server, "_DOC_ADAPTER", adapter), \
                patch.object(server, "_DOC_GATEWAY", link):
            client = TestClient(server.app)
            client.get("/limits")
            if kind in ("text", "legacy text"):
                resp = client.post("/translate", json={"text": "Close the valve.",
                                                       "lang_to": "Ukrainian"})
            else:
                name, data = ("a.txt", b"Close the valve.") if kind == "txt file" \
                    else ("a.docx", short_docx())
                resp = client.post("/translate-file", data={"lang_to": "Ukrainian"},
                                   files={"file": (name, data)})
            assert client.get("/health?deep=1").status_code == 503
    finally:
        spy.close()
    events = [json.loads(x[6:]) for x in resp.text.splitlines() if x.startswith("data: ")]
    assert [e for e in events if e["type"] == "error"], events
    assert not [e for e in events if e["type"] in ("result", "download")]
    assert ollama.prompts == [] and ollama.doc_prompts == [] and spy.seen == []


def test_server_settings(gateway):
    adapter, _, _ = load_engine(gateway, None)
    assert adapter.cfg.llm_base_url == gateway.url + "/v1" and adapter._llm_check()
    adapter, _, _ = load_engine(gateway, gateway.url.replace("127.0.0.1", "localhost") + "/v1")
    assert adapter._llm_check()
    adapter, _, refused = load_engine(gateway, gateway.url)       # no /v1
    assert adapter is None and refused == {"docx", "xlsx", "pptx"}
    adapter, _, _ = load_engine(gateway, f"http://127.0.0.1:{free_port()}/v1")
    assert not adapter._llm_check()
