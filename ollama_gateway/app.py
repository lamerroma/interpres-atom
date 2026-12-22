"""Ollama Gateway web app (FastAPI + httpx, one asyncio event loop).

Every model call from every module goes through one ``FairScheduler``.
Bodies of requests and responses are passed through in memory and are never
logged or written to disk.  See ``ollama_gateway/README.md`` for the API.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import Receive, Scope, Send

from ollama_gateway import __version__, metrics
from ollama_gateway.budget import BudgetExceeded, Lease, MemoryBudget
from ollama_gateway.client import (IDENTITY_PATH, NONCE_HEADER, PROOF_HEADER,
                                   identity_answer, identity_request)
from ollama_gateway.config import TAG_RE, Client, Settings
from ollama_gateway.policy import KINDS
from ollama_gateway.scheduler import (FairScheduler, JobCancelled, QueueFull,
                                      QueueTimeout, TicketCancelled)

log = logging.getLogger("ollama_gateway")

# Model calls: go through the queue.
QUEUED_PATHS = (
    "/api/chat", "/api/generate", "/api/embed", "/api/embeddings",
    "/v1/chat/completions", "/v1/completions", "/v1/embeddings",
)
# Cheap metadata calls: authenticated, not queued.
PASSTHROUGH_GET = ("/api/tags", "/api/ps", "/api/version", "/v1/models")
PASSTHROUGH_POST = ("/api/show",)
# Model management: never reachable through the gateway.
BLOCKED_PATHS = ("/api/pull", "/api/push", "/api/create", "/api/copy",
                 "/api/delete", "/api/blobs")

ANONYMOUS = Client(name="anonymous", token="-" * 16, kinds=KINDS)


@dataclass
class Identity:
    client: Client
    owner: Optional[str]
    job: Optional[str]
    kind: str


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 headers: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}


def error_body(path: str, code: str, message: str) -> dict:
    """Ollama-style error for /api/*, OpenAI-style for /v1/*."""
    if path.startswith("/v1/"):
        return {"error": {"message": message, "type": code, "code": code}}
    return {"error": message, "code": code}


def error_response(path: str, err: GatewayError) -> JSONResponse:
    return JSONResponse(error_body(path, err.code, err.message),
                        status_code=err.status, headers=err.headers)


class Gateway:
    def __init__(self, settings: Settings,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.settings = settings
        self.instance = secrets.token_hex(8)     # tells gateway processes apart
        self.scheduler = FairScheduler(settings.slots, settings.max_waiting,
                                       settings.max_waiting_per_owner,
                                       settings.cancelled_job_ttl)
        self.budget = MemoryBudget(settings.max_inflight_bytes,
                                   settings.max_inflight_requests)
        self._transport = transport
        self.http: Optional[httpx.AsyncClient] = None
        self._status_cache: tuple[float, dict] | None = None
        self._status_lock = asyncio.Lock()
        self.last_upstream_ok: Optional[bool] = None

    async def start(self) -> None:
        s = self.settings
        self.http = httpx.AsyncClient(
            base_url=s.ollama_url,
            transport=self._transport,
            trust_env=False,            # never use system proxies
            follow_redirects=False,
            timeout=httpx.Timeout(connect=s.connect_timeout, read=s.read_timeout,
                                  write=s.read_timeout, pool=s.connect_timeout),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=8),
        )

    async def stop(self) -> None:
        if self.http is not None:
            await self.http.aclose()

    # ── authentication ──────────────────────────────────────────────────────
    def _match_token(self, token: str) -> Optional[Client]:
        found = None
        for c in self.settings.clients:
            # compare against every client to keep timing independent of order
            if hmac.compare_digest(c.token.encode(), token.encode()):
                found = c
        return found

    @staticmethod
    def _credential(request: Request) -> str:
        auth = request.headers.get("authorization", "")
        if auth[:7].lower() == "bearer ":
            return auth[7:].strip()
        return ""

    def identify(self, request: Request) -> Identity:
        cred = self._credential(request)
        parts = cred.split(":") if cred else []
        token = parts[0] if parts else ""
        tags = parts[1:]
        if len(tags) > 3:
            raise GatewayError(400, "bad_credentials", "Malformed credentials.")
        client = self._match_token(token) if token else None
        if client is None:
            if self.settings.allow_anonymous and not token:
                client = ANONYMOUS
            else:
                raise GatewayError(401, "unauthorized", "Missing or invalid gateway token.",
                                   {"WWW-Authenticate": "Bearer"})
        tags += [""] * (3 - len(tags))
        owner = request.headers.get("x-interpres-owner") or tags[0] or None
        job = request.headers.get("x-interpres-job") or tags[1] or None
        kind = request.headers.get("x-interpres-kind") or tags[2] or client.default_kind
        for tag in (owner, job):
            if tag is not None and not TAG_RE.match(tag):
                raise GatewayError(400, "bad_tag",
                                   "Owner/job tags may use only A-Z a-z 0-9 _ . - (max 64).")
        if kind not in KINDS:
            raise GatewayError(400, "bad_kind", "Kind must be 'text' or 'file'.")
        if kind not in client.kinds and client is not ANONYMOUS:
            raise GatewayError(403, "kind_not_allowed",
                               "This module may not send requests of this kind.")
        return Identity(client, owner, job, kind)

    def identity(self, request: Request) -> dict:
        """Prove to a client that this is its gateway (``client.py``).

        Asked and answered with an HMAC of the client's token over a nonce,
        so a client can check an address before it trusts it with the token."""
        nonce = request.headers.get(NONCE_HEADER, "")
        asked = request.headers.get(PROOF_HEADER, "")
        found = None
        if re.fullmatch(r"[0-9a-f]{32,64}", nonce):
            for c in self.settings.clients:
                want = identity_request(c.token, nonce)[PROOF_HEADER]
                if hmac.compare_digest(want.encode(), asked.encode()):
                    found = c
        if found is None:
            raise GatewayError(401, "unauthorized", "Missing or invalid identity proof.")
        return {"instance": self.instance,
                "proof": identity_answer(found.token, nonce, self.instance)}

    def require_monitor(self, request: Request) -> None:
        cred = self._credential(request)
        token = cred.split(":")[0]
        for secret in (self.settings.monitor_token, self.settings.admin_token):
            if secret and token and hmac.compare_digest(secret.encode(), token.encode()):
                return
        self.identify(request)

    def require_admin(self, request: Request) -> None:
        token = self._credential(request).split(":")[0]
        secret = self.settings.admin_token
        if not (secret and token and hmac.compare_digest(secret.encode(), token.encode())):
            raise GatewayError(403, "forbidden", "Admin token required.")

    # ── request body ────────────────────────────────────────────────────────
    def lease(self) -> Lease:
        """Count a request in the memory budget before its body is read."""
        try:
            return self.budget.acquire()
        except BudgetExceeded:
            self.scheduler.counters["rejected_memory_budget"] += 1
            raise GatewayError(429, "busy", "Gateway is busy, try again later.",
                               {"Retry-After": "10"}) from None

    async def read_body(self, request: Request, lease: Lease,
                        limit: Optional[int] = None) -> bytes:
        """Read the body into RAM, reserving its bytes in ``lease`` first.

        ``Content-Length`` is reserved before anything is read; chunked
        bodies are reserved chunk by chunk before a chunk is kept.  Bounded
        by ``limit`` (413), the shared budget (429) and ``body_timeout`` (408).
        """
        limit = self.settings.max_body_bytes if limit is None else limit
        declared = request.headers.get("content-length")
        expected = None
        if declared is not None:
            if not declared.isdigit():
                raise GatewayError(400, "bad_request", "Bad Content-Length.")
            expected = int(declared)
            if expected > limit:
                raise GatewayError(413, "too_large", "Request body is too large.")
        try:
            if expected:
                lease.grow(expected)
            chunks: list[bytes] = []
            size = 0
            async with asyncio.timeout(self.settings.body_timeout):
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > limit or (expected is not None and size > expected):
                        raise GatewayError(413, "too_large", "Request body is too large.")
                    if expected is None:
                        lease.grow(len(chunk))
                    chunks.append(chunk)
        except BudgetExceeded:
            self.scheduler.counters["rejected_memory_budget"] += 1
            raise GatewayError(429, "busy", "Gateway is busy, try again later.",
                               {"Retry-After": "10"}) from None
        except TimeoutError:
            self.scheduler.counters["body_timeouts"] += 1
            raise GatewayError(408, "body_timeout",
                               "Request body was not received in time.") from None
        body = b"".join(chunks)
        chunks.clear()
        return body

    def check_model(self, body: bytes) -> None:
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            raise GatewayError(400, "bad_json", "Request body must be JSON.") from None
        if not isinstance(data, dict):
            raise GatewayError(400, "bad_json", "Request body must be a JSON object.")
        allowed = self.settings.allowed_models
        if not allowed:
            return
        model = str(data.get("model") or "")
        names = {model, model + ":latest"} if ":" not in model else {model}
        if not names & set(allowed):
            raise GatewayError(403, "model_not_allowed", "This model is not allowed.")

    # ── status ──────────────────────────────────────────────────────────────
    async def status(self) -> dict:
        async with self._status_lock:
            now = time.monotonic()
            cached = self._status_cache
            if cached and now - cached[0] < self.settings.status_cache_seconds:
                upstream = cached[1]
            else:
                upstream = await self._collect_upstream()
                self._status_cache = (now, upstream)
        return {
            "gateway": {"version": __version__},
            "ollama": upstream["ollama"],
            "queue": self.scheduler.snapshot(),
            "counters": dict(self.scheduler.counters),
            "memory": self.budget.snapshot(),
            "models": upstream["models"],
            "gpu": upstream["gpu"],
        }

    async def _collect_upstream(self) -> dict:
        assert self.http is not None
        mode = self.settings.gpu_metrics
        smi = (metrics.nvidia_smi() if mode != "off" else asyncio.sleep(0, None))
        probe, models, gpus = await asyncio.gather(
            metrics.ollama_probe(self.http), metrics.loaded_models(self.http), smi)
        gpu: dict = {"source": None, "gpus": None}
        if gpus is not None:
            gpu = {"source": "nvidia-smi", "gpus": gpus}
        elif mode == "nvidia-smi":
            gpu = {"source": None, "gpus": None, "error": "nvidia-smi unavailable"}
        from_ps = metrics.gpu_from_models(models)
        if from_ps is not None:
            gpu.update(from_ps)
            if gpu["source"] is None:
                gpu["source"] = "ollama-ps"
        return {"ollama": probe, "models": models, "gpu": gpu}


# ── one queued model call ───────────────────────────────────────────────────


async def _no_receive():
    return {"type": "http.disconnect"}


async def _wait_disconnect(receive: Receive) -> None:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return


def _stream_tail(content_type: str, path: str, code: str, message: str) -> bytes:
    """Error line appended to an already started stream."""
    body = json.dumps(error_body(path, code, message), ensure_ascii=False)
    if "text/event-stream" in content_type:
        return f"data: {body}\n\n".encode()
    if "ndjson" in content_type:
        return (body + "\n").encode()
    return b""


class GatewayCall(Response):
    """ASGI response that queues, calls Ollama and streams the answer back.

    Runs the call as a task raced against client disconnect: if the client
    goes away (while waiting or while the model generates), the task is
    cancelled, the upstream connection is closed (Ollama stops generating)
    and the slot is released.  ``DELETE /gateway/v1/jobs/{job}`` cancels the
    same task.
    """

    def __init__(self, gw: Gateway, ident: Identity, path: str, body: bytes,
                 content_type: str, lease: Lease):
        # not calling Response.__init__: status and headers come from Ollama
        self.background = None
        self.gw, self.ident, self.path, self.body = gw, ident, path, body
        self.lease = lease
        self.bytes_in = len(body)
        self.content_type = content_type or "application/json"
        self.disconnected = False
        self.outcome = "?"
        self.status = 0
        self.bytes_out = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = time.monotonic()
        self._scope = scope
        work = asyncio.ensure_future(self._run(send))
        watcher = asyncio.ensure_future(_wait_disconnect(receive))
        try:
            done, _ = await asyncio.wait({work, watcher},
                                         return_when=asyncio.FIRST_COMPLETED)
            if work not in done:
                self.disconnected = True
                self.gw.scheduler.counters["client_disconnects"] += 1
                work.cancel()
        finally:
            watcher.cancel()
            results = await asyncio.gather(work, watcher, return_exceptions=True)
            self.body = b""
            self.lease.release()
            err = results[0]
            if isinstance(err, Exception) and not isinstance(err, ConnectionAbortedError):
                # type only: exception messages could quote upstream data
                log.error("call failed: %s", type(err).__name__)
            log.info("call client=%s kind=%s path=%s status=%s outcome=%s "
                     "bytes_in=%d bytes_out=%d seconds=%.2f",
                     self.ident.client.name, self.ident.kind, self.path,
                     self.status, "disconnected" if self.disconnected else self.outcome,
                     self.bytes_in, self.bytes_out, time.monotonic() - started)

    async def _send_error(self, send: Send, err: GatewayError) -> None:
        self.status = err.status
        self.outcome = err.code
        resp = error_response(self.path, err)
        await resp(self._scope, _no_receive, send)

    async def _run(self, send: Send) -> None:
        gw, sched, s = self.gw, self.gw.scheduler, self.gw.settings
        ticket = None
        upstream: Optional[httpx.Response] = None
        response_started = False
        upstream_complete = False
        # True from the moment the request may have reached Ollama (even
        # before response headers) until its body has been fully read
        maybe_generating = False
        upstream_ct = ""
        try:
            try:
                ticket = sched.submit(self.ident.client.name, self.ident.owner,
                                      self.ident.job, self.ident.kind)
            except JobCancelled:
                await self._send_error(send, GatewayError(
                    409, "cancelled", "This job was cancelled."))
                return
            except QueueFull as e:
                await self._send_error(send, GatewayError(
                    429, "queue_full", "Translation queue is full, try again later.",
                    {"Retry-After": "30"} if e.scope == "total" else {"Retry-After": "10"}))
                return
            ticket.task = asyncio.current_task()
            try:
                await sched.wait(ticket, s.queue_timeout)
            except QueueTimeout:
                await self._send_error(send, GatewayError(
                    503, "queue_timeout", "Timed out waiting in the queue.",
                    {"Retry-After": "30"}))
                return
            except TicketCancelled:
                await self._send_error(send, GatewayError(409, "cancelled", "Cancelled."))
                return

            deadline = asyncio.get_running_loop().time() + s.request_timeout
            assert gw.http is not None
            req = gw.http.build_request("POST", self.path, content=self.body,
                                        headers={"content-type": self.content_type})
            try:
                maybe_generating = True
                async with asyncio.timeout_at(deadline):
                    upstream = await gw.http.send(req, stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                maybe_generating = False   # no connection: nothing reached Ollama
                gw.last_upstream_ok = False
                sched.counters["upstream_unavailable"] += 1
                await self._send_error(send, GatewayError(
                    502, "ollama_unavailable", "Ollama server is unavailable."))
                return
            except (httpx.TimeoutException, TimeoutError):
                sched.counters["upstream_timeouts"] += 1
                await self._send_error(send, GatewayError(
                    504, "ollama_timeout", "Ollama did not answer in time."))
                return
            except httpx.HTTPError:
                gw.last_upstream_ok = False
                sched.counters["upstream_errors"] += 1
                await self._send_error(send, GatewayError(
                    502, "ollama_error", "Ollama connection failed."))
                return
            gw.last_upstream_ok = True

            upstream_ct = upstream.headers.get("content-type", "application/json")
            self.status = upstream.status_code
            headers = [(b"content-type", upstream_ct.encode("latin-1")),
                       (b"cache-control", b"no-store"),
                       (b"x-gateway-queue-seconds",
                        f"{ticket.queue_wait:.2f}".encode())]
            await send({"type": "http.response.start", "status": upstream.status_code,
                        "headers": headers})
            response_started = True
            try:
                async with asyncio.timeout_at(deadline):
                    async for chunk in upstream.aiter_raw():
                        if chunk:
                            self.bytes_out += len(chunk)
                            await send({"type": "http.response.body", "body": chunk,
                                        "more_body": True})
            except (httpx.TimeoutException, TimeoutError):
                sched.counters["upstream_timeouts"] += 1
                self.outcome = "upstream_timeout"
                await self._finish(send, upstream_ct, "ollama_timeout",
                                   "Ollama stopped responding.")
                return
            except httpx.HTTPError:
                sched.counters["upstream_errors"] += 1
                self.outcome = "upstream_error"
                await self._finish(send, upstream_ct, "ollama_error",
                                   "Ollama connection broke.")
                return
            upstream_complete = True
            maybe_generating = False
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            self.outcome = "ok" if upstream.status_code < 400 else "upstream_status"
            sched.counters["completed"] += 1
        except asyncio.CancelledError:
            if self.disconnected or ticket is None or not ticket.cancelled:
                raise
            # cancelled through the API: tell the client, end the task
            self.outcome = "cancelled"
            try:
                if response_started:
                    await self._finish(send, upstream_ct, "cancelled", "Cancelled.")
                else:
                    await self._send_error(send, GatewayError(409, "cancelled", "Cancelled."))
            except Exception:
                pass
        finally:
            try:
                if upstream is not None:
                    # closing an unfinished stream drops the TCP connection;
                    # Ollama then stops the generation at its next token
                    await upstream.aclose()
            except BaseException:  # noqa: BLE001 - the slot must still be freed
                pass
            if ticket is not None:
                if maybe_generating and not upstream_complete:
                    # aborted after the request may have reached Ollama (also
                    # before headers): hold the slot for the grace period
                    sched.release_after_grace(ticket, s.abort_grace)
                else:
                    sched.release(ticket)

    async def _finish(self, send: Send, content_type: str, code: str, msg: str) -> None:
        tail = _stream_tail(content_type, self.path, code, msg)
        if not tail:
            # plain JSON already half sent: break the connection so the client
            # sees an incomplete response instead of truncated JSON
            raise ConnectionAbortedError(code)
        await send({"type": "http.response.body", "body": tail, "more_body": False})


# ── app ─────────────────────────────────────────────────────────────────────

def create_app(settings: Settings,
               transport: Optional[httpx.AsyncBaseTransport] = None) -> FastAPI:
    from contextlib import asynccontextmanager

    gw = Gateway(settings, transport)

    @asynccontextmanager
    async def lifespan(app):
        await gw.start()
        log.info("gateway %s started: slots=%d clients=%d models=%s",
                 __version__, settings.slots, len(settings.clients),
                 ",".join(settings.allowed_models) or "any")
        try:
            yield
        finally:
            await gw.stop()

    app = FastAPI(title="Interpres-Atom Ollama Gateway", version=__version__,
                  docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.gateway = gw

    @app.exception_handler(GatewayError)
    async def _gateway_error(request: Request, exc: GatewayError):
        return error_response(request.url.path, exc)

    # ── service endpoints ───────────────────────────────────────────────────
    @app.get(IDENTITY_PATH)
    async def identity(request: Request):
        return JSONResponse(gw.identity(request), headers={"cache-control": "no-store"})

    @app.get("/gateway/health")
    async def health():
        return {"status": "ok"}

    @app.get("/gateway/v1/status")
    async def status(request: Request):
        gw.require_monitor(request)
        return JSONResponse(await gw.status(), headers={"cache-control": "no-store"})

    @app.get("/gateway/v1/jobs/{job}")
    async def job_state(job: str, request: Request):
        ident = gw.identify(request)
        if not TAG_RE.match(job):
            raise GatewayError(400, "bad_tag", "Bad job tag.")
        return gw.scheduler.job_state(ident.client.name, job)

    @app.delete("/gateway/v1/jobs/{job}")
    async def cancel_job(job: str, request: Request):
        ident = gw.identify(request)
        if not TAG_RE.match(job):
            raise GatewayError(400, "bad_tag", "Bad job tag.")
        return {"cancelled": gw.scheduler.cancel_job(ident.client.name, job)}

    @app.put("/gateway/v1/slots")
    async def set_slots(request: Request):
        gw.require_admin(request)
        lease = gw.lease()
        try:
            raw = await gw.read_body(request, lease, limit=1024)
        finally:
            lease.release()
        try:
            slots = int(json.loads(raw).get("slots"))
        except (ValueError, TypeError, AttributeError):
            raise GatewayError(400, "bad_request", "Body must be {\"slots\": N}.") from None
        if not 1 <= slots <= 64:
            raise GatewayError(400, "bad_request", "slots must be 1..64.")
        gw.scheduler.set_slots(slots)
        log.info("slots set to %d", slots)
        return {"slots": gw.scheduler.slots}

    # ── Ollama-compatible endpoints ─────────────────────────────────────────
    @app.api_route("/", methods=["GET", "HEAD"])
    async def root():
        return PlainTextResponse("Ollama is running")

    async def passthrough(request: Request, method: str):
        gw.identify(request)
        assert gw.http is not None
        path = request.url.path
        lease = gw.lease()
        try:
            body = (await gw.read_body(request, lease, limit=64 * 1024)
                    if method == "POST" else None)
            resp = await gw.http.request(
                method, path, content=body,
                headers={"content-type": request.headers.get("content-type",
                                                             "application/json")},
                timeout=httpx.Timeout(10.0))
        except httpx.HTTPError:
            raise GatewayError(502, "ollama_unavailable",
                               "Ollama server is unavailable.") from None
        finally:
            lease.release()
        if path in ("/api/tags", "/v1/models") and settings.allowed_models:
            return JSONResponse(_filter_models(path, resp, settings.allowed_models),
                                status_code=resp.status_code)
        return _plain(resp)

    async def passthrough_get(request: Request):
        return await passthrough(request, "GET")

    async def passthrough_post(request: Request):
        return await passthrough(request, "POST")

    for p in PASSTHROUGH_GET + ("/v1/models/{model:path}",):
        app.add_api_route(p, passthrough_get, methods=["GET"])
    for p in PASSTHROUGH_POST:
        app.add_api_route(p, passthrough_post, methods=["POST"])

    async def queued(request: Request):
        ident = gw.identify(request)
        lease = gw.lease()
        try:
            body = await gw.read_body(request, lease)
            gw.check_model(body)
        except BaseException:
            lease.release()
            raise
        # from here the lease is released by GatewayCall on every path
        return GatewayCall(gw, ident, request.url.path, body,
                           request.headers.get("content-type", "application/json"),
                           lease)

    for p in QUEUED_PATHS:
        app.add_api_route(p, queued, methods=["POST"])

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD"])
    async def blocked(rest: str, request: Request):
        gw.identify(request)
        if any(request.url.path.startswith(b) for b in BLOCKED_PATHS):
            raise GatewayError(403, "forbidden",
                               "Model management is not available through the gateway.")
        raise GatewayError(404, "not_found", "Unknown endpoint.")

    return app


def _plain(resp: httpx.Response):
    return Response(content=resp.content, status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/json"),
                    headers={"cache-control": "no-store"})


def _filter_models(path: str, resp: httpx.Response, allowed: tuple[str, ...]) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    allowed_set = set(allowed) | {a + ":latest" for a in allowed if ":" not in a}
    if path == "/api/tags":
        data["models"] = [m for m in data.get("models", [])
                          if isinstance(m, dict) and m.get("name") in allowed_set]
    else:
        data["data"] = [m for m in data.get("data", [])
                        if isinstance(m, dict) and m.get("id") in allowed_set]
    return data
