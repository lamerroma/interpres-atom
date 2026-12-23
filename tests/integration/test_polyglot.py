"""Experimental Polyglot engine, end to end (docs/v2/adapters/POLYGLOT.md).

Real processes on 127.0.0.1: a fake Ollama, the real gateway, the real Node.js
service with the real Polyglot 1.14.0, and Interpres-Atom.  Synthetic texts
only, no GPU.  Needs Node.js >= 22.13 and ``npm ci --ignore-scripts`` in
``polyglot_service/``; skipped otherwise.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
import pytest

import polyglot_client
import text_adapter
import translate_server as server
from ollama_gateway.app import create_app
from ollama_gateway.config import Client, Settings
from tests.gateway.servers import ServerThread, free_port

HERE = os.path.dirname(os.path.abspath(__file__))
SERVICE = os.path.join(HERE, "..", "..", "polyglot_service")
NODE = shutil.which("node")


def _node_ready() -> bool:
    if not NODE or not os.path.isdir(os.path.join(SERVICE, "node_modules")):
        return False
    major, minor = subprocess.run([NODE, "-p", "process.versions.node"], capture_output=True,
                                  text=True).stdout.split(".")[:2]
    return (int(major), int(minor)) >= (22, 13)


needs_node = pytest.mark.skipif(not _node_ready(),
                                reason="needs Node.js >= 22.13 and polyglot_service/node_modules")

IA = "ia-token-0123456789abcdef"
PG = "pg-token-0123456789abcdef"
MODEL = "rinex20/translategemma3:12b"
SOURCE = "The primary circuit pressure is 17.6 MPa."


class Ollama:
    """/api/generate, /api/chat and /api/tags; records every request."""

    def __init__(self):
        self.reset()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, status, obj):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                owner.requests.append(("GET", self.path, dict(self.headers), None))
                self._json(200, {"models": [{"name": MODEL}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append(("POST", self.path, dict(self.headers), body))
                if owner.status != 200:
                    return self._json(owner.status, {"error": "secret upstream detail"})
                chat = self.path == "/api/chat"
                prompt = body["messages"][-1]["content"] if chat else body["prompt"]
                text = owner.answer(prompt.rsplit("\n\n\n", 1)[-1])
                with owner.lock:
                    owner.active += 1
                    owner.max_active = max(owner.max_active, owner.active)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    for i in range(0, len(text), 4):
                        self._line(chat, text[i:i + 4], done=False)
                        time.sleep(owner.delay)
                    if not owner.broken:
                        self._line(chat, "", done=True)
                except OSError:
                    owner.disconnects += 1
                finally:
                    with owner.lock:
                        owner.active -= 1

            def _line(self, chat, piece, done):
                obj = {"done": done}
                obj.update({"message": {"content": piece}} if chat else {"response": piece})
                if done:
                    obj.update(done_reason=owner.done_reason, eval_count=10,
                               eval_duration=250_000_000)
                self.wfile.write(json.dumps(obj).encode() + b"\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reset(self):
        self.requests, self.lock = [], threading.Lock()
        self.active = self.max_active = self.disconnects = 0
        self.status, self.delay, self.broken, self.done_reason = 200, 0.0, False, "stop"
        self.answer = lambda text: "UK " + text

    def calls(self, path="/api/generate"):
        return [body for method, p, _, body in self.requests if method == "POST" and p == path]


@contextmanager
def polyglot_service(gateway_url: str, **env):
    port = free_port()
    proc = subprocess.Popen(
        [NODE, "--permission", "--allow-fs-read=" + os.path.realpath(SERVICE), "server.mjs"],
        cwd=SERVICE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "POLYGLOT_GATEWAY_URL": gateway_url,
             "POLYGLOT_PORT": str(port), **env})
    try:
        first = proc.stdout.readline()
        assert "service on port" in first, first + proc.stdout.read()
        svc = polyglot_client.PolyglotService(f"http://127.0.0.1:{port}")
        svc.proc = proc
        yield svc
    finally:
        proc.terminate()
        proc.wait(10)


@pytest.fixture(scope="module")
def ollama():
    srv = Ollama()
    yield srv
    srv.server.shutdown()


@pytest.fixture(scope="module")
def trap():
    """Where Polyglot would go by itself; must never be called."""
    srv = Ollama()
    yield srv
    srv.server.shutdown()


@pytest.fixture(scope="module")
def gateway(ollama):
    settings = Settings(ollama_url=ollama.url,
                        clients=(Client("interpres", IA, ("text", "file")),
                                 Client("polyglot", PG, ("text",))),
                        gpu_metrics="off", abort_grace=0.1,
                        connect_timeout=2.0, read_timeout=10.0).validate()
    srv = ServerThread(create_app(settings)).start()
    yield srv
    srv.stop()


@pytest.fixture(scope="module")
def polyglot(gateway, trap):
    with polyglot_service(gateway.url, OLLAMA_HOST=trap.url, OLLAMA_API_KEY="cloud-key",
                          POLYGLOT_PROVIDER="colab", POLYGLOT_MODEL="translategemma:27b") as svc:
        yield svc


@contextmanager
def app(gateway_url, service, token=PG):
    link = text_adapter.GatewayLink(gateway_url, token, queue_timeout=30)
    with patch.dict(server.CFG, {"base_url": "http://127.0.0.1:9/v1", "model": MODEL,
                                 "llm_timeout": 10, "retry": 1}), \
            patch.object(server, "_GATEWAY", text_adapter.GatewayLink(gateway_url, IA)), \
            patch.object(server, "_GATEWAY_CONFIGURED", True), \
            patch.object(server, "_POLYGLOT", service), \
            patch.object(server, "_POLYGLOT_GATEWAY", link), \
            patch.dict(os.environ, {"INTERPRES_POLYGLOT": "1", "INTERPRES_TEXT_ENGINE": ""}):
        srv = ServerThread(server.app).start()
        try:
            yield srv
        finally:
            srv.stop()


@pytest.fixture
def ia(ollama, gateway, polyglot):
    ollama.reset()
    with app(gateway.url, polyglot) as srv:
        yield srv


def session(srv) -> httpx.Client:
    client = httpx.Client(base_url=srv.url, timeout=30)
    client.get("/limits")                       # receive the ia_sid cookie
    return client


def request(text=SOURCE, **kw) -> dict:
    return {"text": text, "lang_from": "English", "lang_to": "Ukrainian", "model": MODEL,
            "use_shared_glossary": False, **kw}


class Run:
    """One streamed request in a background thread."""

    def __init__(self, client, body, path="/polyglot/translate"):
        self.client, self.events, self.leave = client, [], threading.Event()
        self.thread = threading.Thread(target=self._run, args=(path, body), daemon=True)
        self.thread.start()

    def _run(self, path, body):
        with self.client.stream("POST", path, json=body) as resp:
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    self.events.append(json.loads(line[6:]))
                if self.leave.is_set():
                    return

    def of(self, kind):
        return [e for e in list(self.events) if e["type"] == kind]

    def wait_for(self, kind):
        wait_until(lambda: self.of(kind), f"no {kind} event in {self.events}")
        return self.of(kind)[0]

    def join(self):
        self.thread.join(20)
        assert not self.thread.is_alive(), "the stream did not end"
        return self


def wait_until(pred, message="condition not met", timeout=10.0):
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, message
        time.sleep(0.02)


def translate(srv, body=None) -> Run:
    return Run(session(srv), body or request()).join()


def error_of(run: Run) -> str:
    assert not run.of("result"), run.events
    assert run.events[-1]["type"] == "done"
    return run.of("error")[0]["text"]


# ── switch ──────────────────────────────────────────────────────────────────
def test_page_is_off_by_default(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.delenv("INTERPRES_POLYGLOT", raising=False)
    client = TestClient(server.app)
    assert "polyglot_enabled" not in server.DEFAULTS
    assert client.get("/polyglot").status_code == 404
    assert client.get("/polyglot/info").status_code == 404
    assert client.post("/polyglot/translate", json=request()).status_code == 404
    assert 'href="/polyglot"' not in client.get("/").text


def test_switch_in_config_and_environment(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.delenv("INTERPRES_POLYGLOT", raising=False)
    client = TestClient(server.app)
    with patch.dict(server.CFG, {"polyglot_enabled": True}):
        assert 'href="/polyglot"' in client.get("/").text
        assert "Експериментальна сторінка" in client.get("/polyglot").text
        monkeypatch.setenv("INTERPRES_POLYGLOT", "0")       # the environment wins
        assert client.get("/polyglot").status_code == 404


def test_without_gateway_it_refuses(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setenv("INTERPRES_POLYGLOT", "1")
    with patch.object(server, "_GATEWAY", None):
        assert server._load_polyglot() == (None, None)
    with patch.object(server, "_POLYGLOT", None), patch.object(server, "_POLYGLOT_GATEWAY", None):
        client = TestClient(server.app)
        assert client.get("/polyglot/info").json()["ok"] is False
        answer = client.post("/polyglot/translate", json=request()).text
    assert "налаштовано неповністю" in answer and '"result"' not in answer


# ── translation ─────────────────────────────────────────────────────────────
@needs_node
def test_result_is_polyglots_own_without_postprocessing(ia, ollama):
    answer = "Тиск у **першому контурі** становить 17,6 МПа, 1234."
    ollama.answer = lambda text: answer
    run = translate(ia, request(SOURCE + " 1 234."))
    result = run.of("result")[0]
    # /translate would restore "17.6" and "1 234" here
    assert result["text"] == answer
    assert "".join(e["text"] for e in run.of("delta")) == answer
    assert result["model"] == MODEL and result["chunks"] == 1 and result["warnings"] == []
    assert result["duration_ms"] >= result["queue_ms"] >= 0
    assert (result["output_tokens"], result["eval_ms"]) == (10, 250)


@needs_node
def test_everything_goes_through_the_gateway(ia, ollama, trap, gateway):
    done = gateway.config.app.state.gateway.scheduler.counters["completed"]
    assert translate(ia).of("result")
    assert gateway.config.app.state.gateway.scheduler.counters["completed"] == done + 1
    assert {(m, p) for m, p, _, _ in ollama.requests} == {
        ("GET", "/api/tags"), ("POST", "/api/generate")}
    call, = ollama.calls()
    assert call["model"] == MODEL and call["options"]["num_ctx"] == 8192
    # neither OLLAMA_HOST nor the cloud settings of the environment were used
    assert trap.requests == []
    sent = json.dumps([h for _, _, h, _ in ollama.requests])
    assert PG not in sent and IA not in sent and "cloud-key" not in sent


@needs_node
def test_long_text_is_translated_in_parts(ia, ollama):
    text = "\n\n".join(f"Paragraph {i}. " + "Steam generator. " * 60 for i in range(9))
    run = translate(ia, request(text))
    result = run.of("result")[0]
    assert result["chunks"] == len(ollama.calls()) > 1
    assert [e["done"] for e in run.of("progress")] == list(range(result["chunks"]))
    assert all(f"Paragraph {i}." in result["text"] for i in range(9))


@needs_node
def test_info_lists_models_and_languages(ia):
    info = session(ia).get("/polyglot/info").json()
    assert info["ok"] and info["version"] == "1.14.0" and info["models"] == [MODEL]
    names = {lang["value"] for lang in info["languages"]}
    assert {"English", "Ukrainian", "German"} <= names
    assert not {"Latin", "Esperanto", "Tagalog"} & names        # unknown to Polyglot


# ── glossary ────────────────────────────────────────────────────────────────
@needs_node
def test_own_glossary_reaches_the_prompt(ia, ollama):
    run = translate(ia, request(glossary=[{"source": "primary circuit", "target": "перший контур"},
                                          {"source": "turbine", "target": "турбіна"}]))
    prompt = ollama.calls()[0]["prompt"]
    assert '"primary circuit" → "перший контур"' in prompt
    assert "турбіна" not in prompt              # the term is not in the text
    assert run.of("result")[0]["terms_used"] == 1


@needs_node
def test_shared_glossary_and_priority_of_own_terms(ia, ollama):
    translate(ia, request(use_shared_glossary=True))
    assert '"primary circuit" → "перший контур"' in ollama.calls()[0]["prompt"]
    translate(ia, request(use_shared_glossary=True,
                          glossary=[{"source": "Primary circuit", "target": "контур №1"}]))
    prompt = ollama.calls()[1]["prompt"]
    assert "контур №1" in prompt and "перший контур" not in prompt
    translate(ia)
    assert "IMPORTANT" not in ollama.calls()[2]["prompt"]


@needs_node
def test_glossary_input_is_checked(ia, ollama):
    client = session(ia)
    for bad in ({"source": "a\nb", "target": "x"}, {"source": "  ", "target": "x"},
                {"source": "a" * 201, "target": "x"}, {"source": "a"}):
        assert client.post("/polyglot/translate", json=request(glossary=[bad])).status_code == 422
    many = [{"source": str(i), "target": "x"} for i in range(101)]
    assert client.post("/polyglot/translate", json=request(glossary=many)).status_code == 422
    # a glossary that does not fit into the context is an error, not a cut prompt
    terms = [{"source": "circuit" + " " * i + "x", "target": "я" * 200} for i in range(100)]
    text = " ".join(t["source"] for t in terms)
    assert "глосарієм" in error_of(translate(ia, request(text, glossary=terms)))
    assert ollama.calls() == []


# ── validation ──────────────────────────────────────────────────────────────
@needs_node
def test_validation_warnings(ia, ollama):
    ollama.answer = lambda text: text
    assert "збігається з оригіналом" in translate(ia).of("result")[0]["warnings"][0]
    ollama.answer = lambda text: "Так"
    long = "The steam generator is tested before start-up of the unit."
    assert "втрачено" in translate(ia, request(long)).of("result")[0]["warnings"][0]
    ollama.answer = lambda text: "Перший абзац."
    warnings = translate(ia, request("First part.\n\nSecond.")).of("result")[0]["warnings"]
    assert warnings == [polyglot_client.paragraph_warning("a\n\nb", "a")]
    # cut by num_predict, or empty: Polyglot keeps the source text and says so
    ollama.done_reason = "length"
    result = translate(ia).of("result")[0]
    assert result["text"] == SOURCE and "ОРИГІНАЛ" in result["warnings"][0]
    ollama.reset()
    ollama.answer = lambda text: ""
    result = translate(ia).of("result")[0]
    assert result["text"] == SOURCE and "порожню" in result["warnings"][0]


# ── queue ───────────────────────────────────────────────────────────────────
@needs_node
def test_one_queue_with_the_text_adapter_and_other_users(ia, ollama):
    ollama.delay = 0.12
    first = Run(session(ia), request("Valve " * 20))
    first.wait_for("delta")
    second = Run(session(ia), request("Pump"))
    adapter = Run(session(ia), {"text": "Turbine", "lang_from": "English",
                                "lang_to": "Ukrainian"}, path="/translate")
    assert second.wait_for("queue")["ahead"] >= 1
    for run in (first, second, adapter):
        assert run.join().of("result"), run.events
    assert ollama.max_active == 1
    assert len(ollama.calls()) == 2 and len(ollama.calls("/api/chat")) == 1
    assert "Valve" not in second.of("result")[0]["text"]
    assert second.of("result")[0]["queue_ms"] > 0


# ── cancellation ────────────────────────────────────────────────────────────
@needs_node
def test_stop_running_job_stops_the_model(ia, ollama):
    ollama.delay = 0.1
    client = session(ia)
    run = Run(client, request("Valve " * 100))
    run.wait_for("delta")
    job = run.wait_for("id")["text"]
    assert session(ia).post(f"/stop/{job}").status_code == 404      # someone else's job
    assert client.get(f"/jobs/{job}/progress").json()["state"] == "running"
    assert client.post(f"/stop/{job}").status_code == 200
    run.join()
    assert not run.of("result") and not run.of("error")
    wait_until(lambda: ollama.disconnects == 1 and ollama.active == 0, "the model still works")


@needs_node
def test_stop_waiting_job_never_reaches_the_model(ia, ollama):
    ollama.delay = 0.1
    first = Run(session(ia), request("Valve " * 15))
    first.wait_for("delta")
    client = session(ia)
    second = Run(client, request("Pump"))
    assert second.wait_for("queue")["ahead"] >= 1
    client.post("/stop/" + second.wait_for("id")["text"])
    second.join()
    assert not second.of("result")
    assert first.join().of("result")
    assert len(ollama.calls()) == 1


@needs_node
def test_closed_page_stops_the_model(ia, ollama):
    ollama.delay = 0.1
    run = Run(session(ia), request("Valve " * 100))
    run.wait_for("delta")
    run.leave.set()
    run.join()
    wait_until(lambda: ollama.disconnects == 1 and ollama.active == 0, "the model still works")
    wait_until(lambda: len(server._active) == 0, "the job is still registered")


# ── errors ──────────────────────────────────────────────────────────────────
@needs_node
def test_missing_model_is_not_downloaded(ia, ollama):
    message = error_of(translate(ia, request(model="translategemma:27b")))
    assert "недоступна" in message
    assert ollama.calls() == [] and not ollama.calls("/api/pull")


@needs_node
def test_model_server_errors(ia, ollama):
    ollama.status = 500
    message = error_of(translate(ia))
    assert "недоступний" in message and "secret" not in message
    assert len(ollama.calls()) == 1                     # no hidden retries
    ollama.reset()
    ollama.broken = True                                # a part is not a result
    assert "обірвалася" in error_of(translate(ia))


@needs_node
def test_input_errors(ia, ollama):
    assert "відрізнятися" in error_of(translate(ia, request(lang_to="English")))
    assert "не підтримує" in error_of(translate(ia, request(lang_to="Latin")))
    assert "Введіть" in error_of(translate(ia, request("  \n ")))
    assert "довгий" in error_of(translate(ia, request("a" * 30001)))
    assert ollama.requests == []


@needs_node
def test_wrong_token_is_refused(ollama, gateway, polyglot):
    ollama.reset()
    with app(gateway.url, polyglot, token="wrong-token-0123456789") as srv:
        assert "справжність" in error_of(translate(srv))
    assert ollama.requests == []


@needs_node
def test_address_that_is_not_the_gateway_gets_nothing(ollama, gateway):
    """POLYGLOT_GATEWAY_URL pointing at Ollama itself would bypass the queue."""
    ollama.reset()
    with polyglot_service(ollama.url) as svc, app(gateway.url, svc) as srv:
        assert "справжність" in error_of(translate(srv))
    assert [p for _, p, _, _ in ollama.requests] == ["/gateway/v1/identity"]
    assert PG not in json.dumps(ollama.requests)


@needs_node
def test_gateway_down(gateway):
    with polyglot_service(f"http://127.0.0.1:{free_port()}") as svc, app(gateway.url, svc) as srv:
        assert "Шлюз" in error_of(translate(srv))


@needs_node
def test_service_dies_during_a_job(ollama, gateway):
    ollama.reset()
    ollama.delay = 0.1
    with polyglot_service(gateway.url) as svc, app(gateway.url, svc) as srv:
        run = Run(session(srv), request("Valve " * 100))
        run.wait_for("delta")
        svc.proc.kill()
        assert "Сервіс Polyglot недоступний" in error_of(run.join())
        wait_until(lambda: ollama.active == 0, "the model still works")
        # and when it is not there at all
        assert "Сервіс Polyglot недоступний" in error_of(translate(srv))
        info = session(srv).get("/polyglot/info").json()
        assert info["ok"] is False and "Polyglot" in info["error"]


# ── page ────────────────────────────────────────────────────────────────────
@needs_node
@pytest.mark.skipif(not NODE or subprocess.run([NODE, "-e", "require('playwright')"],
                                               capture_output=True).returncode != 0,
                    reason="playwright not installed")
def test_page_in_a_browser(ia, ollama):
    ollama.delay = 0.05
    ollama.answer = lambda text: "Тиск 17,6 МПа, клапан <b>K-101</b>."
    script = os.path.join(HERE, "..", "ui", "polyglot_ui_check.cjs")
    run = subprocess.run([NODE, script, ia.url], capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stderr[-2000:]
    seen = json.loads(run.stdout.strip().splitlines()[-1])
    assert "рядок 1" in seen["bad_glossary"]
    assert seen["result"] == "Тиск 17,6 МПа, клапан <b>K-101</b>."      # text, not HTML
    assert "Час перекладу" in seen["metrics"] and MODEL in seen["metrics"]
    assert "Абзаців" in seen["warnings"]
    assert seen["stopped"] == "Зупинено"
    assert seen["stored"] == 0 and seen["errors"] == []


# ── privacy ─────────────────────────────────────────────────────────────────
@needs_node
def test_service_needs_the_permission_model():
    run = subprocess.run([NODE, "server.mjs"], cwd=SERVICE, capture_output=True, text=True,
                         timeout=20, env={**os.environ, "POLYGLOT_GATEWAY_URL": "http://127.0.0.1:9"})
    assert run.returncode == 2 and "--permission" in run.stderr


@needs_node
def test_no_text_in_logs_or_statistics(ollama, gateway, caplog):
    ollama.reset()
    word = "Zyxwvut"
    with polyglot_service(gateway.url) as svc, app(gateway.url, svc) as srv:
        translate(srv, request(word, glossary=[{"source": word, "target": "Секрет"}]))
        ollama.status = 500
        translate(srv, request(word))
        svc.proc.terminate()
        output = svc.proc.stdout.read()
    assert "engine_unavailable" in output
    rows = json.dumps(server.get_recent_stats(5), ensure_ascii=False)
    assert '"polyglot"' in rows
    for place in (output, caplog.text, rows):
        assert word not in place and "Секрет" not in place and PG not in place
