"""Gateway-mode details of the text adapter and the read-only code layout.

Small stub HTTP servers on 127.0.0.1; synthetic data only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import text_adapter
from text_adapter import (Cancelled, EngineBusy, EngineRejected, EngineTimeout,
                          EngineUnavailable, OllamaChatClient, TextTranslator,
                          TranslatorSettings)

TOKEN = "unit-token-0123456789abcdef"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Stub:
    """Answers /api/chat with ``status`` (and an NDJSON body for 200)."""

    def __init__(self, status=200, lines=(), header_delay=0.0):
        self.status, self.lines, self.header_delay = status, list(lines), header_delay
        self.calls = 0
        self.auth: list[str] = []
        stub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stub.calls += 1
                stub.auth.append(self.headers.get("Authorization", ""))
                time.sleep(stub.header_delay)
                body = b"".join((json.dumps(x) + "\n").encode() for x in stub.lines)
                self.send_response(stub.status)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def gw_client(url, **kw):
    link = text_adapter.GatewayLink(url, TOKEN, salt="s")
    return OllamaChatClient(url, "m", headers=link.credentials("sess", "job1"), **kw)


DONE = {"done": True, "done_reason": "stop", "message": {"content": ""}}


@pytest.mark.parametrize("status,error", [
    (401, EngineRejected), (403, EngineRejected), (409, Cancelled),
    (429, EngineBusy), (503, EngineBusy), (504, EngineTimeout),
    (502, EngineUnavailable)])
def test_gateway_statuses_map_to_adapter_errors(status, error):
    stub = Stub(status)
    try:
        with pytest.raises(error):
            gw_client(stub.url, read_timeout=5).chat("p", threading.Event())
    finally:
        stub.close()


@pytest.mark.parametrize("code,error", [
    ("cancelled", Cancelled), ("ollama_timeout", EngineTimeout),
    ("ollama_unavailable", EngineUnavailable), ("ollama_error", EngineUnavailable),
    ("something_else", EngineRejected)])
def test_gateway_stream_error_line_maps_by_code(code, error):
    stub = Stub(200, [{"message": {"content": "Hal"}, "done": False},
                      {"error": "x", "code": code}])
    try:
        with pytest.raises(error):
            gw_client(stub.url, read_timeout=5).chat("p", threading.Event())
    finally:
        stub.close()


def test_bearer_credentials_sent_and_hidden():
    stub = Stub(200, [{"message": {"content": "ok"}, "done": False}, DONE])
    try:
        client = gw_client(stub.url, read_timeout=5)
        assert client.chat("p", threading.Event()).text == "ok"
        token, owner, job, kind = stub.auth[0][len("Bearer "):].split(":")
        assert (token, job, kind) == (TOKEN, "job1", "text")
        assert owner and "sess" not in owner
        assert TOKEN not in repr(client)
    finally:
        stub.close()


def test_queue_wait_before_headers_is_allowed():
    """Headers come only when the gateway grants a slot: read_timeout alone
    would abort a call that is simply waiting in the queue."""
    stub = Stub(200, [{"message": {"content": "ok"}, "done": False}, DONE],
                header_delay=1.5)
    try:
        assert gw_client(stub.url, read_timeout=0.5, queue_timeout=3).chat(
            "p", threading.Event()).text == "ok"
        with pytest.raises(EngineTimeout):
            OllamaChatClient(stub.url, "m", read_timeout=0.5).chat("p", threading.Event())
    finally:
        stub.close()


def test_busy_gateway_is_not_retried():
    stub = Stub(429)
    try:
        tr = TextTranslator(gw_client(stub.url, read_timeout=5),
                            TranslatorSettings(retries=3),
                            postprocess=lambda s, o, t: o)
        with pytest.raises(EngineBusy):
            list(tr.translate("Hello.", "English", "Ukrainian"))
        assert stub.calls == 1
    finally:
        stub.close()


def test_gateway_link_validates_token():
    for bad in ("", "short", "has:colon-0123456789", "has space 0123456789"):
        with pytest.raises(ValueError):
            text_adapter.GatewayLink("http://127.0.0.1:1", bad)
    with pytest.raises(ValueError):
        text_adapter.GatewayLink("ftp://x", TOKEN)
    a = text_adapter.GatewayLink("http://127.0.0.1:1", TOKEN)
    b = text_adapter.GatewayLink("http://127.0.0.1:1", TOKEN)
    assert a.owner("sess") != b.owner("sess")      # per-process salt
    assert a.owner("sess") == a.owner("sess")
    assert a.cancel("job") is None                 # unreachable: no exception


def test_code_directory_stays_read_only(tmp_path):
    """With INTERPRES_STATS_DB / INTERPRES_CONFIG_FILE elsewhere, importing the
    server and logging a translation writes nothing next to the code."""
    data = tmp_path / "data" / "nested"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
               INTERPRES_STATS_DB=str(data / "stats.db"),
               INTERPRES_CONFIG_FILE=str(tmp_path / "cfg" / "translator_config.json"),
               INTERPRES_GATEWAY_URL="", INTERPRES_ADMIN_PASSWORD="")
    before = _listing(ROOT)
    script = ("import translate_server as s\n"
              "s.log_stat(ip=None, kind='text', filename=None, file_ext=None,"
              " lang_from='English', lang_to='Ukrainian', chars=5, pages=None,"
              " duration=0.1, status='success', error=None)\n")
    out = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert (data / "stats.db").exists()
    assert _listing(ROOT) == before


def test_unwritable_stats_dir_fails_clearly(tmp_path):
    if os.geteuid() == 0:
        target = "/proc/interpres-test/stats.db"     # root ignores file modes
    else:
        ro = tmp_path / "ro"
        ro.mkdir()
        ro.chmod(0o500)
        target = str(ro / "stats.db")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", INTERPRES_STATS_DB=target,
               INTERPRES_CONFIG_FILE=str(tmp_path / "translator_config.json"))
    out = subprocess.run([sys.executable, "-c", "import translate_server"], cwd=ROOT,
                         env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode != 0
    assert "INTERPRES_STATS_DB" in out.stderr


def _listing(root):
    skip = {".git", "__pycache__", ".pytest_cache", "node_modules"}
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        found += [os.path.relpath(os.path.join(dirpath, f), root) for f in filenames]
    return sorted(found)
