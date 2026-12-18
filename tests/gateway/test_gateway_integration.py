"""End-to-end tests: real gateway + fake Ollama, both under uvicorn.

Synthetic data only.  Covers concurrency limit, fairness between users and
modules, streaming, cancellation (active, waiting, by disconnect, races,
late retries), Ollama outage and recovery, isolation and log privacy.
"""

from __future__ import annotations

import json
import logging
import threading
import time

import httpx
import pytest

from ollama_gateway.app import create_app
from ollama_gateway.config import Client, Settings
from tests.gateway.fake_ollama import FakeOllama
from tests.gateway.servers import ServerThread, free_port

IA = "ia-token-0123456789abcdef"        # Interpres-Atom backend: text + file
DT = "dt-token-0123456789abcdef"        # DocuTranslate: file only
PDF = "pdf-token-0123456789abcdef"      # PDFMathTranslate Next: file only
MON = "monitor-token-0123456789"
ADM = "admin-token-0123456789ab"


@pytest.fixture(scope="module")
def fake():
    f = FakeOllama()
    srv = ServerThread(f).start()
    f.url = srv.url
    yield f
    srv.stop()


def make_gateway(ollama_url, **over):
    s = Settings(
        ollama_url=ollama_url,
        clients=(Client("interpres", IA, ("text", "file")),
                 Client("docutranslate", DT, ("file",)),
                 Client("pdfmath", PDF, ("file",))),
        monitor_token=MON, admin_token=ADM,
        gpu_metrics="off", status_cache_seconds=0, abort_grace=0.2,
        connect_timeout=1.0, read_timeout=5.0,
    )
    for k, v in over.items():
        setattr(s, k, v)
    s.validate()
    return ServerThread(create_app(s)).start()


@pytest.fixture
def gw(fake):
    fake.state.reset()
    srv = make_gateway(fake.url)
    yield srv
    srv.stop()


def body(text, tokens=5, delay=0.01, model="fake:1b", stream=True, path="/api/chat"):
    b = {"model": model, "stream": stream,
         "options": {"fake_tokens": tokens, "fake_delay": delay}}
    if path == "/api/generate":
        b["prompt"] = text
    else:
        b["messages"] = [{"role": "user", "content": text}]
    return b


def auth(token, owner=None, job=None, kind=None):
    cred = ":".join([token] + [x or "" for x in (owner, job, kind)]).rstrip(":")
    return {"Authorization": f"Bearer {cred}"}


def ndjson_text(raw: str) -> str:
    out = []
    for line in raw.splitlines():
        if line.strip():
            out.append((json.loads(line).get("message") or {}).get("content", ""))
    return "".join(out)


def post(gw, text, token=IA, path="/api/chat", timeout=30, **kw):
    owner, job, kind = kw.pop("owner", None), kw.pop("job", None), kw.pop("kind", None)
    return httpx.post(gw.url + path, json=body(text, path=path, **kw),
                      headers=auth(token, owner, job, kind), timeout=timeout)


def wait_until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def status(gw, token=MON):
    return httpx.get(gw.url + "/gateway/v1/status",
                     headers={"Authorization": f"Bearer {token}"}).json()


def gens_by_text(fake):
    with fake.state.lock:
        return {g.text: g for g in fake.state.generations}


# ── basics ──────────────────────────────────────────────────────────────────

def test_auth_and_endpoint_allowlist(gw):
    assert httpx.get(gw.url + "/gateway/health").json() == {"status": "ok"}
    assert httpx.post(gw.url + "/api/chat", json=body("x")).status_code == 401
    r = httpx.post(gw.url + "/api/chat", json=body("x"),
                   headers={"Authorization": "Bearer wrong-token-0123456789"})
    assert r.status_code == 401
    r = httpx.post(gw.url + "/v1/chat/completions", json=body("x"))
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"
    for path in ("/api/pull", "/api/delete", "/api/create", "/api/copy", "/api/push"):
        r = httpx.post(gw.url + path, json={"model": "x"}, headers=auth(IA))
        assert r.status_code == 403, path
    assert httpx.post(gw.url + "/api/whatever", headers=auth(IA)).status_code == 404
    # tags on a token are validated
    r = post(gw, "x", owner="bad owner!")
    assert r.status_code == 400


def test_streams_ndjson_and_openai(gw, fake):
    r = post(gw, "hello one")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-ndjson")
    assert ndjson_text(r.text) == "ECHO:hello one"
    assert "x-gateway-queue-seconds" in r.headers

    r = post(gw, "hello two", path="/api/generate")
    assert ndjson_text(r.text) == "ECHO:hello two"

    r = post(gw, "hello three", path="/v1/chat/completions", token=DT)
    assert r.headers["content-type"].startswith("text/event-stream")
    parts = [json.loads(l[6:])["choices"][0]["delta"]["content"]
             for l in r.text.splitlines() if l.startswith("data: {")]
    assert "".join(parts) == "ECHO:hello three"
    assert r.text.rstrip().endswith("data: [DONE]")

    r = post(gw, "hello four", path="/v1/chat/completions", token=DT, stream=False)
    assert r.json()["choices"][0]["message"]["content"] == "ECHO:hello four"

    # authorization header never reaches Ollama
    with fake.state.lock:
        assert all("authorization" not in h for _, _, h in fake.state.requests)


def test_passthrough_and_model_allowlist(fake):
    fake.state.reset()
    srv = make_gateway(fake.url, allowed_models=("fake:1b",))
    try:
        r = httpx.post(srv.url + "/api/chat", json=body("x", model="other:7b"),
                       headers=auth(IA))
        assert r.status_code == 403
        r = httpx.post(srv.url + "/api/chat", json=body("ok"), headers=auth(IA))
        assert r.status_code == 200
        tags = httpx.get(srv.url + "/api/tags", headers=auth(IA)).json()
        assert [m["name"] for m in tags["models"]] == ["fake:1b"]
        models = httpx.get(srv.url + "/v1/models", headers=auth(DT)).json()
        assert [m["id"] for m in models["data"]] == ["fake:1b"]
        assert httpx.get(srv.url + "/api/tags").status_code == 401
    finally:
        srv.stop()


def test_body_size_limit(fake):
    srv = make_gateway(fake.url, max_body_bytes=1000)
    try:
        r = post(srv, "x" * 2000)
        assert r.status_code == 413
    finally:
        srv.stop()


# ── concurrency, isolation, fairness ────────────────────────────────────────

def test_many_users_one_slot_no_cross_talk(gw, fake):
    results = {}

    def user(i):
        token = (IA, DT, PDF)[i % 3]
        kind = "text" if token == IA and i % 2 else "file"
        text = f"user-{i}-secret-{i * 7919}"
        r = post(gw, text, token=token, owner=f"u{i}", kind=kind, tokens=4, delay=0.02)
        results[i] = (r.status_code, ndjson_text(r.text), text)

    threads = [threading.Thread(target=user, args=(i,)) for i in range(9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 9
    for code, got, text in results.values():
        assert code == 200
        assert got == "ECHO:" + text          # each user gets only its own answer
    assert fake.state.max_active == 1          # GPU limit held across modules
    assert status(gw)["queue"]["active"] == 0


def _start_document(gw, token, owner, chunks, kind="file", delay=0.05, tokens=4):
    """Submit all chunks of a document at once (worst case: no client limit)."""
    threads = []
    for c in range(chunks):
        t = threading.Thread(target=post, args=(gw, f"{owner}-chunk-{c}"),
                             kwargs=dict(token=token, owner=owner, job=f"{owner}-job",
                                         kind=kind, delay=delay, tokens=tokens))
        t.start()
        threads.append(t)
        time.sleep(0.01)
    return threads


def test_short_text_does_not_wait_for_whole_document(gw, fake):
    doc = _start_document(gw, DT, "alice", 8)
    assert wait_until(lambda: status(gw)["queue"]["waiting"] >= 6)
    t0 = time.monotonic()
    r = post(gw, "bob short text", token=IA, owner="bob", kind="text")
    waited = time.monotonic() - t0
    assert ndjson_text(r.text) == "ECHO:bob short text"
    for t in doc:
        t.join()
    order = [g.text for g in sorted(fake.state.generations, key=lambda g: g.started)]
    pos = order.index("bob short text")
    # served right after the chunk that held the GPU when it arrived
    done_before = [x for x in order[:pos] if x.startswith("alice")]
    assert len(done_before) <= 2, order
    assert waited < 8 * 4 * 0.05, waited       # far less than the whole document


def test_fair_between_users_of_different_modules(gw, fake):
    a = _start_document(gw, DT, "alice", 6)          # DocuTranslate, user A
    assert wait_until(lambda: status(gw)["queue"]["waiting"] >= 4)
    b = _start_document(gw, PDF, "carol", 2)         # PDF module, user C
    c = _start_document(gw, IA, "dave", 2, kind="file")  # IA documents, user D
    for t in a + b + c:
        t.join()
    order = [g.text.split("-")[0] for g in
             sorted(fake.state.generations, key=lambda g: g.started)]
    # carol and dave are interleaved with alice instead of waiting for her
    # whole document: both are done before alice's last chunks
    last_alice = max(i for i, o in enumerate(order) if o == "alice")
    assert max(i for i, o in enumerate(order) if o == "carol") < last_alice, order
    assert max(i for i, o in enumerate(order) if o == "dave") < last_alice, order
    assert fake.state.max_active == 1


# ── cancellation ────────────────────────────────────────────────────────────

def _stream_in_thread(gw, text, **kw):
    box = {}

    def run():
        try:
            box["resp"] = post(gw, text, **kw)
        except Exception as e:  # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=run)
    t.start()
    return t, box


def test_cancel_active_job_stops_generation_and_late_retries(gw, fake):
    t, box = _stream_in_thread(gw, "long doc chunk", token=DT, owner="a", job="J1",
                               tokens=300, delay=0.02)
    assert wait_until(lambda: "long doc chunk" in gens_by_text(fake))
    nxt, nbox = _stream_in_thread(gw, "next user text", token=IA, owner="b", kind="text")
    assert wait_until(lambda: status(gw)["queue"]["waiting"] == 1)
    r = httpx.delete(gw.url + "/gateway/v1/jobs/J1", headers=auth(DT))
    assert r.json() == {"cancelled": 1}
    t.join(5)
    nxt.join(10)
    resp = box["resp"]
    tail = [json.loads(l) for l in resp.text.splitlines() if l.strip()][-1]
    assert tail.get("code") == "cancelled"
    gens = gens_by_text(fake)
    long_gen, next_gen = gens["long doc chunk"], gens["next user text"]
    assert long_gen.outcome == "disconnected"          # Ollama stopped generating
    assert long_gen.ended - long_gen.started < 300 * 0.02 / 2
    # next call started only after the cancelled inference really ended
    assert next_gen.started >= long_gen.ended
    assert ndjson_text(nbox["resp"].text) == "ECHO:next user text"
    # a late retry of a chunk of the cancelled job is refused, not run
    r = post(gw, "late retry", token=DT, owner="a", job="J1")
    assert r.status_code == 409
    assert "late retry" not in gens_by_text(fake)
    st = httpx.get(gw.url + "/gateway/v1/jobs/J1", headers=auth(DT)).json()
    assert st["state"] == "cancelled"


def test_cancel_waiting_job_never_reaches_ollama(gw, fake):
    t, _ = _stream_in_thread(gw, "blocker", token=IA, owner="x", job="B",
                             tokens=50, delay=0.02)
    assert wait_until(lambda: "blocker" in gens_by_text(fake))
    w, wbox = _stream_in_thread(gw, "waiting chunk", token=DT, owner="y", job="W")
    assert wait_until(lambda: httpx.get(gw.url + "/gateway/v1/jobs/W",
                                        headers=auth(DT)).json()["state"] == "waiting")
    assert httpx.get(gw.url + "/gateway/v1/jobs/W", headers=auth(DT)).json()["ahead"] == 1
    assert httpx.delete(gw.url + "/gateway/v1/jobs/W", headers=auth(DT)).json() == {"cancelled": 1}
    w.join(5)
    assert wbox["resp"].status_code == 409
    t.join(10)
    assert "waiting chunk" not in gens_by_text(fake)
    q = status(gw)["queue"]
    assert q["active"] == 0 and q["waiting"] == 0


def test_cancel_start_race_leaks_nothing(gw, fake):
    for i in range(15):
        job = f"race{i}"
        t, _ = _stream_in_thread(gw, f"race {i}", token=IA, owner="r", job=job,
                                 tokens=20, delay=0.01)
        time.sleep(0.002 * (i % 5))
        httpx.delete(gw.url + f"/gateway/v1/jobs/{job}", headers=auth(IA))
        t.join(10)
        assert not t.is_alive()
    assert wait_until(lambda: status(gw)["queue"]["active"] == 0
                      and status(gw)["queue"]["waiting"] == 0, timeout=3)
    assert wait_until(lambda: fake.state.active == 0)
    r = post(gw, "after races")
    assert ndjson_text(r.text) == "ECHO:after races"


def test_client_disconnect_while_generating(gw, fake):
    with httpx.Client(timeout=10) as c:
        with c.stream("POST", gw.url + "/api/chat",
                      json=body("disconnect me", tokens=300, delay=0.02),
                      headers=auth(IA)) as r:
            it = r.iter_raw()
            next(it)                     # first token arrived
    # leaving the block closed the connection
    assert wait_until(lambda: gens_by_text(fake)["disconnect me"].outcome
                      == "disconnected", timeout=3)
    assert wait_until(lambda: status(gw)["queue"]["active"] == 0, timeout=3)
    assert status(gw)["counters"].get("client_disconnects", 0) >= 1
    assert ndjson_text(post(gw, "then next").text) == "ECHO:then next"


def test_client_disconnect_while_waiting(gw, fake):
    t, _ = _stream_in_thread(gw, "holder", tokens=60, delay=0.02)
    assert wait_until(lambda: "holder" in gens_by_text(fake))
    with pytest.raises(httpx.ReadTimeout):
        post(gw, "impatient", token=DT, timeout=0.3)
    assert wait_until(lambda: status(gw)["queue"]["waiting"] == 0, timeout=3)
    t.join(10)
    time.sleep(0.1)
    assert "impatient" not in gens_by_text(fake)


# ── failures ────────────────────────────────────────────────────────────────

def test_ollama_down_then_recovers(fake):
    port = free_port()
    srv = make_gateway(f"http://127.0.0.1:{port}")
    try:
        t0 = time.monotonic()
        r = post(srv, "while down")
        assert r.status_code == 502 and r.json()["code"] == "ollama_unavailable"
        assert time.monotonic() - t0 < 3
        r = post(srv, "while down", path="/v1/chat/completions", token=DT)
        assert r.status_code == 502 and r.json()["error"]["code"] == "ollama_unavailable"
        st = status(srv)
        assert st["ollama"]["reachable"] is False
        assert st["queue"]["active"] == 0 and st["queue"]["waiting"] == 0
        # Ollama comes back: no gateway restart needed
        again = FakeOllama()
        up = ServerThread(again, port=port).start()
        try:
            assert ndjson_text(post(srv, "after recovery").text) == "ECHO:after recovery"
            assert status(srv)["ollama"]["reachable"] is True
        finally:
            up.stop()
    finally:
        srv.stop()


def test_upstream_error_status_is_passed_and_slot_freed(gw, fake):
    b = body("boom")
    b["options"]["fake_status"] = 500
    r = httpx.post(gw.url + "/api/chat", json=b, headers=auth(IA))
    assert r.status_code == 500
    assert status(gw)["queue"]["active"] == 0
    assert ndjson_text(post(gw, "fine").text) == "ECHO:fine"


def test_queue_timeout_and_limits(fake):
    fake.state.reset()
    srv = make_gateway(fake.url, queue_timeout=0.3, max_waiting_per_owner=1)
    try:
        t, _ = _stream_in_thread(srv, "slow", tokens=60, delay=0.02)
        assert wait_until(lambda: "slow" in gens_by_text(fake))
        w, wbox = _stream_in_thread(srv, "w1", token=DT, owner="o")
        assert wait_until(lambda: status(srv)["queue"]["waiting"] == 1)
        r = post(srv, "w2", token=DT, owner="o")      # same owner, over limit
        assert r.status_code == 429
        w.join(5)
        assert wbox["resp"].status_code == 503       # queue timeout
        assert wbox["resp"].headers.get("retry-after")
        t.join(10)
        assert status(srv)["queue"]["waiting"] == 0
    finally:
        srv.stop()


# ── isolation and privacy ───────────────────────────────────────────────────

def test_module_cannot_claim_other_kind_or_touch_foreign_jobs(gw, fake):
    r = post(gw, "jump the queue", token=DT, kind="text")
    assert r.status_code == 403
    t, _ = _stream_in_thread(gw, "ia job", token=IA, owner="u", job="SHARED",
                             tokens=40, delay=0.02)
    assert wait_until(lambda: "ia job" in gens_by_text(fake))
    # same job tag from another module is a different job
    assert httpx.get(gw.url + "/gateway/v1/jobs/SHARED", headers=auth(DT)).json()["state"] == "idle"
    assert httpx.delete(gw.url + "/gateway/v1/jobs/SHARED", headers=auth(DT)).json() == {"cancelled": 0}
    assert httpx.get(gw.url + "/gateway/v1/jobs/SHARED", headers=auth(IA)).json()["state"] == "running"
    t.join(10)
    assert gens_by_text(fake)["ia job"].outcome == "done"


def test_status_api(gw, fake):
    post(gw, "warm up")
    for tok in (MON, ADM, IA):
        st = status(gw, tok)
        assert st["ollama"]["reachable"] is True and st["ollama"]["version"]
        assert st["queue"]["slots"] == 1
        assert {"active", "waiting", "active_by_kind", "waiting_by_kind"} <= set(st["queue"])
        assert st["models"][0]["name"] == "fake:1b"
        assert st["gpu"]["source"] == "ollama-ps"
        assert st["gpu"]["vram_used_by_models_bytes"] == 1500
    assert httpx.get(gw.url + "/gateway/v1/status").status_code == 401
    raw = httpx.get(gw.url + "/gateway/v1/status", headers=auth(MON)).text
    assert "u1" not in raw and "warm up" not in raw


def test_slots_change_admin_only(gw, fake):
    r = httpx.put(gw.url + "/gateway/v1/slots", json={"slots": 2}, headers=auth(IA))
    assert r.status_code == 403
    r = httpx.put(gw.url + "/gateway/v1/slots", json={"slots": 2},
                  headers={"Authorization": f"Bearer {ADM}"})
    assert r.json() == {"slots": 2}
    threads = [_stream_in_thread(gw, f"par {i}", owner=f"p{i}", tokens=10, delay=0.03)[0]
               for i in range(4)]
    for t in threads:
        t.join(10)
    assert fake.state.max_active == 2


def test_no_texts_or_tokens_in_logs(gw, fake, caplog):
    secret = "TOP-SECRET-REACTOR-PARAMETER-42"
    caplog.set_level(logging.DEBUG)
    post(gw, secret, owner="o1", job="j1")
    post(gw, secret, path="/v1/chat/completions", token=DT)
    httpx.post(gw.url + "/api/chat", json=body(secret, model="x"),
               headers={"Authorization": "Bearer wrong-" + secret})
    b = body(secret)
    b["options"]["fake_status"] = 500
    httpx.post(gw.url + "/api/chat", json=b, headers=auth(IA))
    t, _ = _stream_in_thread(gw, secret + "-cancel", job="jc", tokens=100, delay=0.02)
    assert wait_until(lambda: (secret + "-cancel") in gens_by_text(fake))
    httpx.delete(gw.url + "/gateway/v1/jobs/jc", headers=auth(IA))
    t.join(5)
    text = caplog.text
    assert "call client=" in text                 # the gateway does log calls…
    for leak in (secret, IA, DT, MON, ADM, "ECHO"):
        assert leak not in text                   # …but never texts or tokens


# ── review fixes (PR 13): memory budget, grace before headers / repeated cancel

import socket  # noqa: E402


def _raw_request(port, path, headers, body_parts, pause=0.0, close_early=False):
    """Send a request with a chunked or slow body over a raw socket."""
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    head = f"POST {path} HTTP/1.1\r\nHost: x\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
    s.sendall(head.encode())
    for part in body_parts:
        s.sendall(part)
        if pause:
            time.sleep(pause)
    if close_early:
        s.close()
        return None
    data = b""
    try:
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    return int(data.split(b" ", 2)[1]) if data else None


def _chunked(payload: bytes, size=500):
    parts = [f"{len(payload[i:i + size]):x}\r\n".encode() + payload[i:i + size] + b"\r\n"
             for i in range(0, len(payload), size)]
    return parts + [b"0\r\n\r\n"]


def test_memory_budget_refuses_instead_of_growing(fake):
    fake.state.reset()
    srv = make_gateway(fake.url, max_body_bytes=4000, max_inflight_bytes=6000,
                       max_inflight_requests=50, body_timeout=0.5)
    try:
        t, _ = _stream_in_thread(srv, "holder", tokens=60, delay=0.02)
        assert wait_until(lambda: "holder" in gens_by_text(fake))
        big = "x" * 3000
        results = []

        def send():
            r = post(srv, big, token=DT, owner=f"o{threading.get_ident()}")
            results.append(r.status_code)

        th = [threading.Thread(target=send) for _ in range(4)]
        for x in th:
            x.start()
        assert wait_until(lambda: status(srv)["queue"]["waiting"] >= 1)
        time.sleep(0.2)
        mem = status(srv)["memory"]
        assert mem["bytes"] <= 6000                  # never above the budget
        # chunked body larger than what is left in the budget -> 429
        code = _raw_request(srv.port, "/api/chat",
                            {"Authorization": f"Bearer {IA}", "Transfer-Encoding": "chunked",
                             "Content-Type": "application/json"},
                            _chunked(json.dumps(body("y" * 3500)).encode()))
        assert code == 429
        for x in th:
            x.join(20)
        t.join(10)
        assert sorted(results).count(429) >= 2 and 200 in results
        # slow body -> 408 and its reservation is returned
        code = _raw_request(srv.port, "/api/chat",
                            {"Authorization": f"Bearer {IA}", "Content-Length": "100",
                             "Content-Type": "application/json"},
                            [b"{", b'"a'], pause=0.4)
        assert code == 408
        # client that disconnects in the middle of its body
        _raw_request(srv.port, "/api/chat",
                     {"Authorization": f"Bearer {IA}", "Content-Length": "3000"},
                     [b"{" * 100], close_early=True)
        assert wait_until(lambda: status(srv)["memory"]["bytes"] == 0
                          and status(srv)["memory"]["requests"] == 0, timeout=3)
        # oversized declared body -> 413 before reading
        code = _raw_request(srv.port, "/api/chat",
                            {"Authorization": f"Bearer {IA}", "Content-Length": "999999"}, [])
        assert code == 413
        assert ndjson_text(post(srv, "still fine").text) == "ECHO:still fine"
    finally:
        srv.stop()


def test_admin_body_is_bounded(gw):
    r = httpx.put(gw.url + "/gateway/v1/slots", content=b"{" + b" " * 5000 + b"}",
                  headers={"Authorization": f"Bearer {ADM}"})
    assert r.status_code == 413


def test_cancel_before_headers_keeps_grace(gw, fake):
    b = body("slow prompt eval", tokens=5)
    b["options"]["fake_header_delay"] = 3.0
    box = {}

    def run():
        box["r"] = httpx.post(gw.url + "/api/chat", json=b,
                              headers=auth(DT, "a", "PRE", "file"), timeout=10)

    t = threading.Thread(target=run)
    t.start()
    assert wait_until(lambda: "slow prompt eval" in gens_by_text(fake))
    nxt, nbox = _stream_in_thread(gw, "after pre-header cancel", token=IA, owner="b")
    assert wait_until(lambda: status(gw)["queue"]["waiting"] == 1)
    t_cancel = time.monotonic()
    assert httpx.delete(gw.url + "/gateway/v1/jobs/PRE", headers=auth(DT)).json() == {"cancelled": 1}
    # repeated cancel during the grace period changes nothing
    assert httpx.delete(gw.url + "/gateway/v1/jobs/PRE", headers=auth(DT)).json() == {"cancelled": 0}
    q = status(gw)["queue"]
    assert q["in_grace"] == 1 and q["waiting"] == 1
    t.join(5)
    nxt.join(10)
    assert box["r"].status_code == 409
    gens = gens_by_text(fake)
    pre, after = gens["slow prompt eval"], gens["after pre-header cancel"]
    assert pre.outcome == "disconnected"
    assert after.started >= pre.ended
    assert after.started - t_cancel >= 0.2 * 0.9      # abort_grace in make_gateway
    assert ndjson_text(nbox["resp"].text) == "ECHO:after pre-header cancel"
    assert status(gw)["counters"]["aborted_generations"] == 1
