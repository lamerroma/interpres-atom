"""Text adapter through the Ollama Gateway (Issues #6, #8), end to end.

Three real HTTP servers on 127.0.0.1: the fake Ollama (``fake_ollama.py``),
the real gateway (``ollama_gateway``) in front of it, and Interpres-Atom
(``translate_server``) with the gateway enabled.  Browsers are played by
``httpx`` clients with their own cookie jars (= sessions).  Synthetic data
only; no GPU.  The real-GPU run stays in the lab (docs/v2/adapters/TEXT.md).

Covered: Bearer credentials and no direct Ollama access, the token never
reaching Ollama or the logs, one shared queue (the local LLMScheduler is not
used), streaming, layout and number checks, cancellation of running and
waiting jobs (stop button and disconnect), late retries refused, session
isolation, refusal without a valid token.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from unittest.mock import patch

import httpx
import pytest

import text_adapter
import translate_server as server
from ollama_gateway.app import create_app
from ollama_gateway.config import Client, Settings
from tests.gateway.servers import ServerThread
from tests.integration.fake_ollama import FakeOllama

IA = "ia-token-0123456789abcdef"
DT = "dt-token-0123456789abcdef"
MON = "monitor-token-0123456789"
MODEL = "rinex20/translategemma3:12b"


# ── servers ─────────────────────────────────────────────────────────────────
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
    ollama.disconnects = 0
    s = Settings(ollama_url=ollama.url,
                 clients=(Client("interpres", IA, ("text", "file")),
                          Client("docutranslate", DT, ("file",))),
                 monitor_token=MON, gpu_metrics="off", status_cache_seconds=0,
                 abort_grace=0.1, connect_timeout=2.0, read_timeout=10.0).validate()
    srv = ServerThread(create_app(s)).start()
    yield srv
    srv.stop()


@pytest.fixture
def ia(gateway):
    """Interpres-Atom with the gateway on; direct Ollama is unreachable."""
    link = text_adapter.GatewayLink(gateway.url, IA, queue_timeout=30)
    cfg = {"base_url": "http://127.0.0.1:9/v1",   # must never be used for text
           "model": MODEL, "llm_timeout": 10, "retry": 1}
    with patch.dict(server.CFG, cfg), \
            patch.object(server, "_GATEWAY", link), \
            patch.object(server, "_GATEWAY_CONFIGURED", True), \
            patch.dict("os.environ", {"INTERPRES_TEXT_ENGINE": ""}):
        srv = ServerThread(server.app).start()
        srv.link = link
        yield srv
        srv.stop()


def session(srv) -> httpx.Client:
    c = httpx.Client(base_url=srv.url, timeout=30)
    c.get("/limits")              # receive the ia_sid cookie
    return c


class Run:
    """One streamed /translate request in a background thread."""

    def __init__(self, client: httpx.Client, text: str):
        self.client, self.text = client, text
        self.events: list[dict] = []
        self.finished_at = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        with self.client.stream("POST", "/translate", json={
                "text": self.text, "lang_from": "English",
                "lang_to": "Ukrainian"}) as resp:
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    self.events.append(json.loads(line[6:]))
        self.finished_at = time.monotonic()

    def wait_for(self, pred, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(pred(e) for e in list(self.events)):
                return True
            time.sleep(0.02)
        return False

    @property
    def id(self) -> str:
        assert self.wait_for(lambda e: e["type"] == "id")
        return next(e["text"] for e in self.events if e["type"] == "id")

    def join(self, timeout=20.0):
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "translation did not finish"
        return self

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]


def gw_status(gateway) -> dict:
    return httpx.get(gateway.url + "/gateway/v1/status",
                     headers={"Authorization": "Bearer " + MON}, timeout=5).json()


def gw_job(gateway, job) -> dict:
    return httpx.get(f"{gateway.url}/gateway/v1/jobs/{job}",
                     headers={"Authorization": "Bearer " + IA}, timeout=5).json()


def wait_until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


# ── tests ───────────────────────────────────────────────────────────────────
def test_translates_through_gateway_with_bearer_token(ia, gateway, ollama):
    text = "Title\n\nThe pump TH-01 delivers 12.5 m3/h.\n\tA\t1 234\tB"
    with patch.object(server._llm, "request", side_effect=AssertionError("local queue")), \
            patch.object(server._llm, "slot", side_effect=AssertionError("local slot")):
        run = Run(session(ia), text).join()
    result = run.of("result")
    assert result, run.events
    assert result[0]["text"] == ("UK<Title>\n\nUK<The pump TH-01 delivers 12.5 m3/h.>\n"
                                 "\tUK<A>\t1 234\tUK<B>")
    assert result[0]["warnings"] == []
    assert run.events[-1]["type"] == "done"
    assert ollama.prompts, "Ollama got nothing: the call did not pass the gateway"
    # the gateway does not forward credentials or labels to Ollama
    for h in ollama.headers:
        assert "authorization" not in h
        assert not any(k.startswith("x-interpres") for k in h)
    assert gw_status(gateway)["counters"]["completed"] >= 1


def test_streaming_and_number_check_kept(ia, ollama):
    ollama.delay = 0.02
    run = Run(session(ia), "The reactor coolant system removes heat from the core "
                           "at 15.5 MPa and 300 degrees.").join()
    assert len(run.of("partial")) >= 2           # streamed while generating
    assert run.of("result")[0]["warnings"] == []

    ollama.delay = 0
    with patch.object(ollama, "answer", lambda prompt: "UK<pressure 15.5 MPa>"):
        run = Run(session(ia), "Pressure 15.5 MPa at 300 degrees.").join()
    warnings = run.of("result")[0]["warnings"]
    assert any("300" in w for w in warnings), warnings


def test_stop_running_job_stops_generation_and_cancels_at_gateway(ia, gateway, ollama):
    ollama.delay = 0.05
    run = Run(session(ia), "A long sentence to translate slowly. " * 4)
    assert run.wait_for(lambda e: e["type"] == "partial")
    started = time.monotonic()
    assert run.client.post(f"/stop/{run.id}").status_code == 200
    run.join(5)
    assert time.monotonic() - started < 3
    assert not run.of("result")
    assert run.events[-1]["type"] == "done"
    assert wait_until(lambda: ollama.active == 0, 3), "generation left running"
    assert wait_until(lambda: gw_job(gateway, run.id)["state"] == "cancelled", 3)


def test_late_retry_of_cancelled_job_is_refused(ia, gateway):
    link = ia.link
    assert link.cancel("job-late") == 0
    client = text_adapter.OllamaChatClient(
        gateway.url, MODEL, headers=link.credentials("sess", "job-late"),
        read_timeout=5)
    with pytest.raises(text_adapter.Cancelled):
        client.chat("Translate to Ukrainian:\n\nHello", threading.Event())


def test_waiting_job_is_cancelled_without_reaching_ollama(ia, gateway, ollama):
    ollama.delay = 0.05
    a = Run(session(ia), "SLOW first user text that takes a while. " * 3)
    assert a.wait_for(lambda e: e["type"] == "partial")
    b = Run(session(ia), "Second user text.")
    # B waits at the gateway (one slot) and sees its position
    assert b.wait_for(lambda e: e["type"] == "queue" and (e["ahead"] or 0) >= 1, 6), b.events
    progress = b.client.get(f"/jobs/{b.id}/progress").json()
    assert progress["state"] == "waiting" and progress["ahead"] >= 1
    assert b.client.post(f"/stop/{b.id}").status_code == 200
    b.join(5)
    assert not b.of("result")
    assert not any("Second user text" in p for p in ollama.prompts)
    a.join(30)
    assert a.of("result"), a.events     # the other user is not affected


def test_disconnect_cancels_job(ia, gateway, ollama):
    ollama.delay = 0.05
    client = session(ia)
    request_id = None
    with client.stream("POST", "/translate", json={
            "text": "A long sentence to translate slowly. " * 4,
            "lang_from": "English", "lang_to": "Ukrainian"}) as resp:
        for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            evt = json.loads(line[6:])
            if evt["type"] == "id":
                request_id = evt["text"]
            if evt["type"] == "partial":
                break                    # browser tab closed
    assert wait_until(lambda: ollama.active == 0, 5), "generation left running"
    assert wait_until(lambda: gw_job(gateway, request_id)["state"] == "cancelled", 5)


def test_short_text_is_not_stuck_behind_long_text(ia, gateway, ollama):
    """No ticket for the whole text: the gateway grants the GPU per call."""
    ollama.delay = 0.03
    paragraphs = [f"Paragraph {i} SLOW about the cooling loop number {i}." for i in range(6)]
    with patch.dict(server.CFG, {"chunk_size": 60}):
        a = Run(session(ia), "\n\n".join(paragraphs))
        assert a.wait_for(lambda e: e["type"] == "partial")
        b = Run(session(ia), "Short.")
        b.join(30)
        a.join(60)
    assert b.of("result") and a.of("result")
    assert b.finished_at < a.finished_at, "short text waited for the whole long text"


def test_sessions_are_isolated(ia, gateway, ollama):
    ollama.delay = 0.05
    seen = []
    real = ia.link.credentials

    def spy(session_id, job):
        headers = real(session_id, job)
        seen.append((session_id, headers["Authorization"]))
        return headers

    alice, bob = session(ia), session(ia)
    with patch.object(ia.link, "credentials", side_effect=spy):
        a = Run(alice, "Alice text to translate slowly. " * 3)
        assert a.wait_for(lambda e: e["type"] == "partial")
        assert bob.post(f"/stop/{a.id}").status_code == 404
        assert bob.get(f"/jobs/{a.id}/progress").status_code == 404
        a.join(30)
        b = Run(bob, "Bob text.").join()
    assert a.of("result") and b.of("result")
    assert "Bob" not in a.of("result")[0]["text"]
    assert "Alice" not in b.of("result")[0]["text"]
    (sid_a, auth_a), (sid_b, auth_b) = seen[0], seen[-1]
    owner_a, owner_b = auth_a.split(":")[1], auth_b.split(":")[1]
    assert sid_a != sid_b and owner_a != owner_b
    # the session cookie itself never leaves Interpres-Atom
    assert sid_a not in auth_a and sid_b not in auth_b
    assert alice.cookies["ia_sid"] not in auth_a


def test_wrong_token_is_refused_by_gateway(ia, gateway, ollama):
    bad = text_adapter.GatewayLink(gateway.url, "wrong-token-0123456789")
    with patch.object(server, "_GATEWAY", bad):
        run = Run(session(ia), "Hello.").join()
    assert not run.of("result")
    assert "Шлюз" in run.of("error")[0]["text"]
    assert not ollama.prompts


def test_without_token_text_translation_refuses(ia, ollama):
    with patch.object(server, "_GATEWAY", None):
        run = Run(session(ia), "Hello.").join()
    assert "шлюз" in run.of("error")[0]["text"]
    assert not ollama.prompts


def test_token_never_logged(ia, gateway, ollama, caplog):
    ollama.delay = 0.02
    with caplog.at_level(logging.DEBUG):
        Run(session(ia), "Logged? Hello.").join()
        run = Run(session(ia), "A long sentence to translate slowly. " * 3)
        assert run.wait_for(lambda e: e["type"] == "partial")
        run.client.post(f"/stop/{run.id}")
        run.join(5)
        with patch.object(server, "_GATEWAY",
                          text_adapter.GatewayLink(gateway.url, "wrong-token-0123456789")):
            Run(session(ia), "Hello.").join()
    text = caplog.text
    assert IA not in text and "wrong-token-0123456789" not in text
    assert "Logged?" not in text
    assert IA not in repr(ia.link)
