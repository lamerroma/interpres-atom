"""Polyglot text engine, end to end (docs/v2/adapters/POLYGLOT.md).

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
import polyglot_layout
import text_adapter
import translate_server as server
from ollama_gateway.app import create_app
from ollama_gateway.config import Client, Settings
from tests import test_polyglot_checks
from tests.gateway.servers import ServerThread, free_port
from tests.test_polyglot_layout import REFERENCE as REPORT_UK, SOURCE as REPORT_EN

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
HY = "hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0"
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
                self._json(200, {"models": [{"name": MODEL}, {"name": HY}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append(("POST", self.path, dict(self.headers), body))
                if owner.status != 200:
                    return self._json(owner.status, {"error": "secret upstream detail"})
                chat = self.path == "/api/chat"
                prompt = body["messages"][-1]["content"] if chat else body["prompt"]
                text = owner.answer(owner.text_of(prompt))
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
                    obj.update(done_reason=owner.done_reason, eval_count=10, prompt_eval_count=90,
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

    @staticmethod
    def text_of(prompt):
        """The text to translate: after Polyglot's or Hy-MT3's instruction."""
        for mark in (":\n\n\n", "without any additional explanation:\n\n"):
            if mark in prompt:
                return prompt.split(mark, 1)[1]
        return prompt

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
            "use_shared_glossary": False, "use_npp_glossary": False, **kw}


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
def test_text_engine_wherever_the_gateway_is_set_up(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.delenv("INTERPRES_POLYGLOT", raising=False)
    client = TestClient(server.app)
    with patch.object(server, "_GATEWAY_CONFIGURED", False):
        assert client.get("/limits").json()["text_engine"] == "adapter"
        assert client.get("/polyglot/info").status_code == 404
        assert client.post("/polyglot/translate", json=request()).status_code == 404
    with patch.object(server, "_GATEWAY_CONFIGURED", True):
        assert client.get("/limits").json()["text_engine"] == "polyglot"
        assert client.get("/polyglot/info").status_code == 200


def test_switch_in_config_and_environment(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.delenv("INTERPRES_POLYGLOT", raising=False)
    client = TestClient(server.app)
    with patch.dict(server.CFG, {"polyglot_enabled": True}):
        assert client.get("/limits").json()["text_engine"] == "polyglot"
        monkeypatch.setenv("INTERPRES_POLYGLOT", "0")       # the environment wins
        assert client.get("/limits").json()["text_engine"] == "adapter"
        assert client.get("/polyglot/info").status_code == 404


def test_default_model_is_a_setting_of_its_own(monkeypatch):
    from starlette.testclient import TestClient
    assert server.DEFAULTS["polyglot_model"] == HY
    assert server.DEFAULTS["model"] == "rinex20/translategemma3:12b"       # documents
    monkeypatch.setenv("INTERPRES_POLYGLOT", "1")
    values = {k: server.DEFAULTS[k] for k in server.ConfigUpdate.model_fields}
    client = TestClient(server.app)
    with patch.object(server, "CFG", dict(server.DEFAULTS)), patch.object(server, "save_config") as save:
        assert client.get("/polyglot/info").json()["current"] == HY
        server._apply_settings(server.ConfigUpdate(**{**values, "polyglot_model": MODEL}).model_dump())
        assert client.get("/polyglot/info").json()["current"] == MODEL
        del values["polyglot_model"]                        # an older client
        server._apply_settings(server.ConfigUpdate(**values).model_dump())
        assert server.CFG["polyglot_model"] == MODEL and save.call_count == 2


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
    assert info["ok"] and info["version"] == "1.14.0" and info["models"] == [MODEL, HY]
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
    terms = run.of("result")[0]["terms"]
    assert (terms["loaded"], terms["found"], terms["in_prompt"]) == (2, 1, 1)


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
    terms = [{"source": f"feedwater circuit {i}", "target": "я" * 200} for i in range(100)]
    text = " ".join(t["source"] for t in terms)
    assert "глосарієм" in error_of(translate(ia, request(text, glossary=terms, mode="polyglot")))
    assert ollama.calls() == []
    # with a profile the terms that do not fit are left out and reported
    report = translate(ia, request(text, glossary=terms)).of("result")[0]["terms"]
    assert 0 < report["in_prompt"] < report["found"]
    assert not all(r["in_prompt"] for r in report["review"])


# ── model profiles ──────────────────────────────────────────────────────────
with open(os.path.join(HERE, "..", "corpus", "polyglot_npp_cases.json"), encoding="utf-8") as _fh:
    CASES = json.load(_fh)

# what PR #20 sent for TranslateGemma; tested on real models in the laboratory
GEMMA_PROMPT = (
    "You are a professional English (en) to Ukrainian (uk) translator. Your goal is to accurately "
    "convey the meaning and nuances of the original English text while adhering to Ukrainian "
    "grammar, vocabulary, and cultural sensitivities.\nProduce only the Ukrainian translation, "
    "without any additional explanations or commentary.{glossary} Please translate the following "
    "English text into Ukrainian:\n\n\n{text}")
GEMMA_GLOSSARY = ("\nIMPORTANT: Use these specific translations for the following terms:\n"
                  "{lines}\n")


@needs_node
@pytest.mark.parametrize("mode", ["auto", "polyglot"])
def test_translategemma_request_is_unchanged(ia, ollama, mode):
    translate(ia, request(mode=mode))
    own = [{"source": "primary circuit", "target": "перший контур"}]
    translate(ia, request(mode=mode, glossary=own))
    plain, with_terms = ollama.calls()
    assert plain == {"model": MODEL, "stream": True, "options": {
        "temperature": 0.1, "num_predict": 256, "num_ctx": 8192},
        "prompt": GEMMA_PROMPT.format(glossary="", text=SOURCE)}
    assert with_terms["options"] == plain["options"]
    assert with_terms["prompt"] == GEMMA_PROMPT.format(text=SOURCE, glossary=GEMMA_GLOSSARY.format(
        lines='"primary circuit" → "перший контур"'))


@needs_node
def test_hy_mt3_request(ia, ollama):
    run = translate(ia, request(model=HY))
    call = ollama.calls()[0]
    assert call["prompt"] == ("Translate the following text into Ukrainian. Note that you should only "
                              "output the translated result without any additional explanation:\n\n"
                              + SOURCE)
    options = dict(call["options"])
    assert options.pop("num_predict") == 4096
    assert options == {"temperature": 0.7, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05,
                       "num_ctx": 8192}
    assert call["truncate"] is False and call["shift"] is False and "system" not in call
    result = run.of("result")[0]
    assert result["profile"] == "hy-mt3" and result["text"] == "UK " + SOURCE
    assert (result["ctx_used"], result["num_ctx"]) == (100, 8192)

    own = [{"source": "primary circuit", "target": "перший контур"},
           {"source": "PRESSURE", "target": "тиск"}]
    translate(ia, request(model=HY, glossary=own))
    assert ollama.calls()[1]["prompt"] == (
        "Reference the following translations:\nprimary circuit translates to перший контур\n"
        "pressure translates to тиск\n\nTranslate the following text into Ukrainian. Note that you "
        "must ONLY output the translated result without any additional explanation:\n\n" + SOURCE)


@needs_node
def test_control_mode_sends_polyglots_request_to_hy_mt3(ia, ollama):
    run = translate(ia, request(model=HY, mode="polyglot"))
    assert ollama.calls()[0]["prompt"] == GEMMA_PROMPT.format(glossary="", text=SOURCE)
    assert ollama.calls()[0]["options"]["temperature"] == 0.1
    assert run.of("result")[0]["profile"] == "control"


@needs_node
@pytest.mark.parametrize("model", [MODEL, HY])
def test_npp_terms_reach_the_prompt(ia, ollama, model):
    client = session(ia)
    for case in CASES:
        result = Run(client, request(case["text"], model=model, use_shared_glossary=True,
                                     use_npp_glossary=True)).join().of("result")[0]
        prompt = ollama.calls()[-1]["prompt"].split(case["text"])[0]
        for target in case["terms"].values():
            assert target in prompt, case["id"]
        assert result["terms"]["loaded"] > 100
        assert result["terms"]["in_prompt"] == result["terms"]["found"] >= len(case["terms"])
        # the fake model only echoes the text: nothing is "detected", nothing is replaced
        assert result["terms"]["detected"] == 0 and result["text"] == "UK " + case["text"]
        if case["id"] == "no-match":
            assert result["terms"]["found"] == 0
            assert "Reference" not in prompt and "IMPORTANT" not in prompt


@needs_node
def test_hy_mt3_context_is_never_exceeded(ia, ollama):
    """Cyrillic text and more terms than fit: the text goes out whole, the
    prompt and the answer fit into 8192 tokens, the rest is reported."""
    words = ["термін" + "бвгдж"[i // 20] + "аеиоу"[i % 5] + "клмн"[i % 20 // 5] for i in range(100)]
    text = " ".join(words) + "\n\n" + "Насос працює. " * 700
    own = [{"source": w, "target": "x" * 190} for w in words]
    result = translate(ia, request(text, model=HY, glossary=own, lang_from="Ukrainian",
                                   lang_to="English")).of("result")[0]
    calls = ollama.calls()
    assert len(calls) > 1
    for call in calls:
        cyrillic = sum(ord(c) > 127 for c in call["prompt"])
        tokens = cyrillic / 2 + (len(call["prompt"]) - cyrillic) / 3
        assert tokens + call["options"]["num_predict"] <= 8192
        assert 256 <= call["options"]["num_predict"] <= 4096
    assert "".join(ollama.text_of(c["prompt"]) for c in calls).replace(" ", "").replace(
        "\n", "") == text.replace(" ", "").replace("\n", "")
    terms = result["terms"]
    assert terms["loaded"] == terms["found"] == 100 and 0 < terms["in_prompt"] < 100
    # each part carries only its own terms
    assert "Reference" not in calls[-1]["prompt"]


@needs_node
def test_hy_mt3_paragraphs_stop_and_broken_answer(ia, ollama):
    text = "First part.\n\nSecond part.\n\nThird part."
    result = translate(ia, request(text, model=HY)).of("result")[0]
    assert result["text"] == "UK " + text and result["warnings"] == []
    ollama.answer = lambda t: "Перша частина. Друга частина. Третя частина."
    joined = translate(ia, request(text, model=HY)).of("result")[0]
    assert joined["text"] == "Перша частина. Друга частина. Третя частина." and joined["status"] == "check"
    assert "об'єднала" in joined["warnings"][0]

    ollama.reset()
    ollama.broken = True
    assert "обірвалася" in error_of(translate(ia, request(model=HY)))
    ollama.reset()
    ollama.delay = 0.1
    client = session(ia)
    run = Run(client, request("Valve " * 100, model=HY))
    run.wait_for("delta")
    client.post("/stop/" + run.wait_for("id")["text"])
    assert not run.join().of("result")
    wait_until(lambda: ollama.disconnects == 1 and ollama.active == 0, "the model still works")


@needs_node
def test_profile_by_model_name():
    code = ("const {profileFor} = await import('./profiles.mjs');"
            "console.log(JSON.stringify(process.argv.slice(1).map(m => profileFor(m).id)))")
    names = {"hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0": "hy-mt3", "hy-mt3-1.8b": "hy-mt3",
             "hf.co/tencent/Hy-MT3-30B-A3B-GGUF:Q4_K_M": "polyglot",
             "translategemma:12b": "polyglot", MODEL: "polyglot", "some/other:7b": "polyglot"}
    out = subprocess.run([NODE, "--input-type=module", "-e", code, *names], cwd=SERVICE,
                         capture_output=True, text=True, timeout=20)
    assert json.loads(out.stdout) == list(names.values()), out.stderr


# ── validation ──────────────────────────────────────────────────────────────
@needs_node
def test_validation_warnings(ia, ollama):
    ollama.answer = lambda text: text
    assert "збігається з оригіналом" in " ".join(translate(ia).of("result")[0]["warnings"])
    ollama.answer = lambda text: "Так."
    long = "The steam generator is tested before start-up of the unit."
    result = translate(ia, request(long)).of("result")[0]
    assert "втрачено" in result["warnings"][0] and result["status"] == "check"
    ollama.answer = lambda text: "Перший абзац."
    result = translate(ia, request("First part.\n\nThe second part of the text.")).of("result")[0]
    assert result["status"] == "partial" and "The second part" in result["warnings"][0]
    # cut by num_predict, or empty: Polyglot keeps the source text and says so
    ollama.done_reason = "length"
    result = translate(ia).of("result")[0]
    assert result["text"] == SOURCE and "ОРИГІНАЛ" in result["warnings"][0]
    assert result["status"] == "partial"
    assert translate(ia, request(mode="polyglot")).of("result")[0]["status"] == "partial"
    ollama.reset()
    ollama.answer = lambda text: ""
    result = translate(ia).of("result")[0]
    assert result["text"] == SOURCE and "порожню" in " ".join(result["warnings"])
    assert result["status"] == "partial"


# ── layout and checks ───────────────────────────────────────────────────────
class Report:
    """The synthetic report in several parts, "translated" line by line."""

    def __init__(self, copies=3):
        pairs = [(line_en, line_uk) for line_en, line_uk in zip(REPORT_EN.split("\n"),
                                                                REPORT_UK.split("\n"))]
        self.lines = {a.strip(): b.strip() for a, b in pairs if a.strip()}
        self.source = "\n\n\n".join([REPORT_EN] * copies)
        self.target = "\n\n\n".join([REPORT_UK] * copies)

    def flat(self, text):
        """What TranslateGemma does: complete, but without blank lines."""
        return "\n".join(self.lines[x.strip()] for x in text.split("\n") if x.strip())


@needs_node
@pytest.mark.parametrize("model", [MODEL, HY])
def test_layout_of_a_long_text_is_restored(ia, ollama, model):
    report = Report()
    ollama.answer = report.flat
    result = translate(ia, request(report.source, model=model)).of("result")[0]
    assert result["chunks"] == len(ollama.calls()) > 1
    assert result["text"] == report.target
    assert (result["status"], result["warnings"], result["checks"]) == ("complete", [], [])
    n = polyglot_layout.paragraph_count(report.source)
    assert (result["structure"]["source"], result["structure"]["result"]) == (n, n)
    assert result["structure"]["model"] == result["chunks"] and result["structure"]["restored"] > n / 2
    # a part does not end with a heading or before the list it announces
    for call in ollama.calls()[:-1]:
        assert ollama.text_of(call["prompt"]).endswith((".", ";"))


@needs_node
def test_control_mode_keeps_the_text_and_only_reports(ia, ollama):
    report = Report()
    ollama.answer = report.flat
    result = translate(ia, request(report.source, mode="polyglot")).of("result")[0]
    parts = [report.flat(ollama.text_of(c["prompt"])) for c in ollama.calls()]
    assert result["text"] == "\n\n".join(parts)
    assert result["structure"]["restored"] == 0
    assert result["structure"]["result"] == len(parts) < result["structure"]["source"]


@needs_node
def test_one_unfinished_part_is_a_partial_translation(ia, ollama):
    report = Report()

    def answer(text):
        return "" if ollama.text_of(ollama.calls()[1]["prompt"] if len(ollama.calls()) > 1 else "") == text \
            else report.flat(text)
    ollama.answer = answer
    result = translate(ia, request(report.source)).of("result")[0]
    left = ollama.text_of(ollama.calls()[1]["prompt"])
    assert result["status"] == "partial" and left in result["text"]
    assert "Переклад неповний" in result["warnings"][0] and "абзаци" in result["warnings"][0]
    assert result["text"].startswith(report.target[:500])


@needs_node
def test_changed_values_are_reported(ia, ollama):
    ollama.answer = lambda text: "Тиск у першому контурі становить 17,9 кПа."
    result = translate(ia).of("result")[0]
    assert result["text"].endswith("17,9 кПа.")                    # nothing is corrected
    assert result["status"] == "check"
    assert result["checks"] == [{"kind": "numbers", "text": "абзац 1: 17.6 → 17,9"}]


@needs_node
def test_a_failed_check_does_not_lose_the_translation(ia):
    with patch.object(server.polyglot_checks, "review", side_effect=RuntimeError):
        result = translate(ia).of("result")[0]
    assert result["text"] == "UK " + SOURCE and "не виконано" in result["warnings"][-1]


@needs_node
def test_stop_between_parts(ia, ollama):
    report = Report()
    ollama.answer, ollama.delay = report.flat, 0.002
    client = session(ia)
    run = Run(client, request(report.source))
    wait_until(lambda: len(run.of("progress")) == 2, "the second part did not start")
    client.post("/stop/" + run.wait_for("id")["text"])
    assert not run.join().of("result") and not run.of("error")
    wait_until(lambda: ollama.active == 0, "the model still works")
    assert len(ollama.calls()) == 2
    # the queue is free: the next job of another user gets its turn
    ollama.delay, ollama.answer = 0.0, lambda text: "Насос зупинено."
    assert translate(ia, request("The pump is stopped.")).of("result")[0]["status"] == "complete"
    assert len(ollama.calls()) == 3


@needs_node
def test_stopped_job_lets_the_waiting_one_start(ia, ollama):
    ollama.delay = 0.1
    client = session(ia)
    first = Run(client, request("Valve " * 100))
    first.wait_for("delta")
    second = Run(session(ia), request("Pump"))
    wait_until(lambda: any(e["ahead"] and e["waited_ms"] > 1500 for e in second.of("queue")),
               "the time in the queue does not grow")
    waiting = [e for e in second.of("queue") if e["ahead"]][-1]
    assert waiting["worked_ms"] < 1000, waiting          # waiting is not work
    client.post("/stop/" + first.wait_for("id")["text"])
    assert not first.join().of("result")
    assert second.join().of("result")[0]["text"] == "UK Pump"
    assert ollama.disconnects == 1
    wait_until(lambda: len(server._active) == 0, "a job is still registered")


@needs_node
@pytest.mark.parametrize("model", [MODEL, HY])
def test_lost_list_item_is_a_partial_translation(ia, ollama, model):
    source, text = test_polyglot_checks.LostListItemTests.texts(drop=(2,))
    ollama.answer = lambda _: text
    result = translate(ia, request(source, model=model)).of("result")[0]
    assert (result["status"], result["completeness"]) == ("partial", "lost")
    assert "Non-Destructive Examination (NDE)" in result["warnings"][0]
    assert result["structure"]["lost"] == 1
    assert result["text"].split() == text.split()                  # nothing is filled in
    assert len(ollama.calls("/api/generate") + ollama.calls("/api/chat")) == 1      # nothing is repeated


@needs_node
def test_parts_are_pieces_of_the_text():
    code = ("const {splitText} = await import('./parts.mjs'); const {readFileSync} = await import('fs');"
            "const {texts, max} = JSON.parse(readFileSync(0, 'utf8'));"
            "console.log(JSON.stringify(texts.map(t => splitText(t, max))))")
    line = "The pump is stopped and the valve is closed. "
    texts = [REPORT_EN, "  short\n", line * 40, "x" * 1000, "😀" * 400, "word " * 300,
             "\r\n\r\n".join([line.strip()] * 20), "- item\n" * 200, "Title\n\n" * 100,
             "\n".join([line.strip()] * 12 + ["HEADING", ""] + [line.strip()] * 12)]
    out = subprocess.run([NODE, "--input-type=module", "-e", code], cwd=SERVICE, text=True,
                         input=json.dumps({"texts": texts, "max": 600}), capture_output=True, timeout=20)
    for text, parts in zip(texts, json.loads(out.stdout), strict=True):
        pos = 0
        for part in parts:
            at = text.index(part, pos)
            assert not text[pos:at].strip() and 0 < len(part) and part == part.strip()
            assert len(part.encode("utf-16-le")) // 2 <= 600
            pos = at + len(part)
        assert not text[pos:].strip()
    assert not any(p.endswith("HEADING") for p in json.loads(out.stdout)[-1])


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
    # a status request through the real gateway may arrive in the meantime
    assert [p for _, p, _, _ in ollama.requests
            if p not in ("/api/ps", "/api/version")] == ["/gateway/v1/identity"]
    assert ollama.calls() == ollama.calls("/api/chat") == []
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
        assert "Сервіс перекладу тексту недоступний" in error_of(run.join())
        wait_until(lambda: ollama.active == 0, "the model still works")
        # and when it is not there at all
        assert "Сервіс перекладу тексту недоступний" in error_of(translate(srv))
        info = session(srv).get("/polyglot/info").json()
        assert info["ok"] is False and "недоступний" in info["error"]


# ── page ────────────────────────────────────────────────────────────────────
@needs_node
@pytest.mark.skipif(not NODE or subprocess.run([NODE, "-e", "require('playwright')"],
                                               capture_output=True).returncode != 0,
                    reason="playwright not installed")
def test_page_in_a_browser(ia, ollama):
    ollama.delay = 0.05
    source, lost = test_polyglot_checks.LostListItemTests.texts(drop=(2,))
    ollama.answer = lambda text: lost if "NDE" in text else "Тиск 17,6 МПа, клапан <b>K-101</b>."
    script = os.path.join(HERE, "..", "ui", "polyglot_ui_check.cjs")
    banner = {"active": True, "id": "1", "text": "<b>Планові роботи</b>", "level": "info", "dismissible": True}
    with patch.object(server.ANNOUNCEMENT, "public", return_value=banner):
        run = subprocess.run([NODE, script, ia.url, source, MODEL], capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stderr[-2000:]
    seen = json.loads(run.stdout.strip().splitlines()[-1])
    assert seen["detected"] == "Англійська"
    assert "рядок 1" in seen["bad_glossary"]
    result = "Тиск 17,6 МПа, клапан <b>K-101</b>."                       # text, not HTML
    assert seen["result"] == result
    # the warnings are beside the translation and are not copied with it
    assert seen["copy"] == "Скопійовано" and seen["copied"] == result
    assert "Абревіатури, MSIV" in seen["notes"]
    assert seen["outcome"] == ["outcome warn", "Переклад завершено, але повноту не підтверджено"]
    assert MODEL in seen["details"] and "абзаців:" in seen["details"]
    assert "знайдено в оригіналі" in seen["details"]
    assert "valve → клапан" not in seen["review"] and "MSIV →" in seen["review"]
    assert "завантажено 0" in seen["without_glossary"]
    assert seen["stopped"].startswith("Переклад скасовано.") and "лише частина" in seen["stopped"]
    assert seen["default_model"] == HY
    assert seen["lost"] == ["outcome bad", "Текст перекладено неповністю"]
    assert seen["announcement"] == "<b>Планові роботи</b>"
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
