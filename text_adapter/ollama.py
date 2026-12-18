"""Minimal client for the local Ollama ``/api/chat`` endpoint.

Transport is the standard library ``http.client`` on purpose:

* it goes only to the configured host and port: no proxy from the
  environment (``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY``), no redirects
  (a 3xx answer is an error), no ``.netrc`` credentials;
* the adapter creates and owns the raw socket before connecting (a polled
  non-blocking connect), hands it to ``HTTPConnection`` and keeps its own
  reference: http.client detaches ``conn.sock`` when the response closes
  the connection (HTTP/1.0, ``Connection: close``), but the watcher still
  shuts the real socket down.  Cancellation and the total deadline thus
  interrupt connecting, waiting for headers, a stalled peer and a line
  that never ends.  Closing the connection is how Ollama is told to
  stop generating; whether the GPU is freed at once must be confirmed with
  the live test (docs/v2/adapters/TEXT.md).

Every request is streamed, also when only the final text is needed, so a
stop does not wait for the model to finish.  ``done_reason == "length"``
(output cut by ``num_predict``) is reported, so a truncated translation is
never returned as complete.

Through the Ollama Gateway (``docs/v2/adapters/TEXT.md``, "Шлюз") the
same client sends ``Authorization: Bearer <token>:<owner>:<job>:text``
(``headers``) and allows ``queue_timeout`` more seconds before the response
headers, because the gateway answers only once the call holds a GPU slot.
Gateway refusals map to adapter errors: 401/403 -> ``EngineRejected``,
409 (job cancelled) -> ``Cancelled``, 429/503 -> ``EngineBusy``; an error
line at the end of a stream maps by its ``code``.

No text, prompt, response or credential is logged; log lines carry only
codes.
"""

from __future__ import annotations

import errno
import http.client
import json
import logging
import select
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Optional
from urllib.parse import urlsplit

from text_adapter.errors import (
    Cancelled,
    EngineBusy,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    TranslationFailed,
)

log = logging.getLogger("translator.text_adapter")

_MAX_LINE = 1 << 20          # one NDJSON line from Ollama
_MAX_BODY = 4 << 20          # /api/tags

# ``code`` of the error line the gateway appends to a broken stream
_STREAM_ERRORS = {
    "cancelled": Cancelled,
    "ollama_timeout": EngineTimeout,
    "ollama_unavailable": EngineUnavailable,
    "ollama_error": EngineUnavailable,
}


@dataclass
class ChatReply:
    text: str
    done_reason: Optional[str]
    prompt_tokens: int = 0
    output_tokens: int = 0

    @property
    def truncated(self) -> bool:
        return self.done_reason == "length"


def native_host(base_url: str) -> str:
    """Ollama root URL; accepts the OpenAI-compatible ``.../v1`` form too."""
    url = (base_url or "").strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    return url


class _Watch:
    """Shuts the connection down when ``cancel`` is set or the deadline passes."""

    def __init__(self, cancel, deadline: float, clock, poll: float = 0.05):
        self.cancel = cancel
        self.deadline = deadline
        self.clock = clock
        self.poll = poll
        self.reason: Optional[str] = None     # "cancel" | "deadline"
        self.sock: Optional[socket.socket] = None
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="ollama-watch", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._done.set()
        self._thread.join(timeout=1)
        return False

    def _run(self):
        while not self._done.wait(self.poll):
            if self.cancel.is_set():
                self.reason = "cancel"
            elif self.clock() >= self.deadline:
                self.reason = "deadline"
            else:
                continue
            self.kill()
            return

    def kill(self):
        # The raw socket, not conn.sock: http.client detaches conn.sock when
        # the response will close the connection (HTTP/1.0, Connection:
        # close) but the response still reads from this socket.
        sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def stopped(self) -> bool:
        return self.cancel.is_set() or self.clock() >= self.deadline

    def check(self):
        """Raise the error that matches why the connection was killed."""
        if self.reason == "cancel" or self.cancel.is_set():
            raise Cancelled()
        if self.reason == "deadline":
            raise EngineTimeout()


class OllamaChatClient:
    def __init__(self, base_url: str, model: str, *,
                 temperature: float = 0.1, num_predict: int = 4096,
                 connect_timeout: float = 10.0, read_timeout: float = 180.0,
                 total_timeout: Optional[float] = None,
                 headers: Optional[Mapping[str, str]] = None,
                 queue_timeout: float = 0.0,
                 clock: Callable[[], float] = time.monotonic):
        url = urlsplit(native_host(base_url))
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("base_url must be an http(s) URL")
        self.scheme = url.scheme
        self.hostname = url.hostname
        self.port = url.port or (443 if url.scheme == "https" else 80)
        self.prefix = url.path.rstrip("/")
        self.model = model
        self.temperature = float(temperature)
        self.num_predict = int(num_predict)
        self.connect_timeout = float(connect_timeout)
        self.read_timeout = float(read_timeout)
        # extra wait allowed before the response headers (gateway queue)
        self.queue_timeout = max(0.0, float(queue_timeout or 0))
        self.total_timeout = float(total_timeout or 2 * read_timeout + self.queue_timeout)
        # credentials for the gateway; kept out of repr and never logged
        self._headers = dict(headers or {})
        self._clock = clock

    @property
    def via_gateway(self) -> bool:
        return bool(self._headers)

    def __repr__(self) -> str:
        return (f"OllamaChatClient(model={self.model!r}, "
                f"gateway={self.via_gateway})")

    # ── transport ───────────────────────────────────────────────────────────
    def _open_socket(self, watch: Optional["_Watch"], timeout: float) -> socket.socket:
        """Connect with a socket the watcher owns from the start.

        The connect is non-blocking and polled, so a cancel or the deadline
        interrupts it too.  (Name resolution itself is not interruptible;
        use an IP address or a local resolver for the Ollama host.)"""
        infos = socket.getaddrinfo(self.hostname, self.port, type=socket.SOCK_STREAM)
        last: Optional[Exception] = None
        for family, kind, proto, _, addr in infos:
            sock = socket.socket(family, kind, proto)
            if watch is not None:
                watch.sock = sock
            try:
                sock.setblocking(False)
                err = sock.connect_ex(addr)
                limit = time.monotonic() + timeout
                while err in (errno.EINPROGRESS, errno.EALREADY, errno.EWOULDBLOCK):
                    if watch is not None and watch.stopped():
                        watch.check()
                    if time.monotonic() >= limit:
                        raise socket.timeout("connect")
                    _, writable, _ = select.select([], [sock], [], 0.05)
                    if writable:
                        err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        break
                if err not in (0, errno.EISCONN):
                    raise OSError(err, "connect failed")
                sock.setblocking(True)
                if self.scheme == "https":
                    sock.settimeout(timeout)
                    sock = ssl.create_default_context().wrap_socket(
                        sock, server_hostname=self.hostname)
                    if watch is not None:
                        watch.sock = sock
                return sock
            except (OSError, Cancelled, EngineTimeout) as e:
                sock.close()
                if not isinstance(e, OSError):
                    raise
                last = e
        raise last or OSError("no address")

    def _request(self, method: str, path: str, body: Optional[bytes],
                 connect_timeout: float, read_timeout: float,
                 watch: Optional["_Watch"] = None):
        sock = self._open_socket(watch, connect_timeout)
        # Until the headers arrive the call may wait in the gateway queue.
        sock.settimeout(read_timeout + self.queue_timeout)
        conn = http.client.HTTPConnection(self.hostname, self.port)
        conn.sock = sock                         # never connects by itself
        headers = {"Accept": "application/x-ndjson, application/json",
                   "Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(self._headers)
        conn.request(method, self.prefix + path, body=body, headers=headers)
        resp = conn.getresponse()
        try:
            sock.settimeout(read_timeout)        # per-recv read timeout
        except OSError:
            pass
        return conn, resp

    # ── chat ────────────────────────────────────────────────────────────────
    def chat(self, prompt: str, cancel: threading.Event,
             on_token: Optional[Callable[[str], None]] = None) -> ChatReply:
        """Send one user message and collect the streamed answer.

        Raises :class:`Cancelled` if ``cancel`` is set, or a
        :class:`TextAdapterError` subclass on failure.
        """
        if cancel.is_set():
            raise Cancelled()
        body = json.dumps({
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "options": {
                "temperature": self.temperature,
                "num_predict": self.num_predict,
            },
        }, ensure_ascii=False).encode("utf-8")
        watch = _Watch(cancel, self._clock() + self.total_timeout, self._clock)
        with watch:
            try:
                _, resp = self._request("POST", "/api/chat", body,
                                        self.connect_timeout, self.read_timeout, watch)
                watch.check()
                self._check_status(resp.status, self.via_gateway)
                return self._collect(resp, on_token, watch)
            except (Cancelled, EngineTimeout, EngineRejected, EngineUnavailable,
                    EngineBusy, TranslationFailed):
                watch.check()
                raise
            except socket.timeout as e:
                watch.check()
                raise EngineTimeout() from e
            except Exception as e:
                # OSError, HTTPException, or what http.client raises when the
                # watcher closes the socket under it (ValueError,
                # AttributeError): report why it was closed, else unavailable.
                watch.check()
                log.warning("Ollama chat transport error: %s", type(e).__name__)
                raise EngineUnavailable() from e
            finally:
                watch.kill()

    @staticmethod
    def _check_status(status: int, gateway: bool = False) -> None:
        if status == 200:
            return
        log.warning("Ollama chat HTTP %s", status)
        if gateway:
            if status in (401, 403):
                raise EngineRejected("Шлюз мовної моделі відхилив доступ сервісу перекладу. "
                                     "Зверніться до адміністратора.")
            if status == 409:
                raise Cancelled()            # the job was cancelled at the gateway
            if status == 504:
                raise EngineTimeout()
        if status == 429 or (gateway and status == 503):
            raise EngineBusy()
        if status == 404:
            raise EngineRejected("Модель перекладу не знайдена на сервері. "
                                 "Зверніться до адміністратора.")
        if 300 <= status < 400:
            raise EngineRejected()  # redirects are never followed
        if status >= 500:
            raise EngineUnavailable()
        raise EngineRejected()

    @staticmethod
    def _collect(resp, on_token, watch) -> ChatReply:
        parts: list[str] = []
        done = None
        while True:
            line = resp.readline(_MAX_LINE)
            watch.check()
            if not line:
                break
            if not line.endswith(b"\n") and len(line) >= _MAX_LINE:
                raise TranslationFailed()
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("error"):
                code = data.get("code")
                log.warning("Ollama stream reported an error (%s)",
                            code if code in _STREAM_ERRORS else "-")
                raise _STREAM_ERRORS.get(code, EngineRejected)()
            token = (data.get("message") or {}).get("content") or ""
            if token:
                parts.append(token)
                if on_token is not None:
                    on_token(token)
                    watch.check()
            if data.get("done") is True:
                done = data
                break
        if done is None:
            raise TranslationFailed("Потік відповіді моделі обірвався до завершення.")
        return ChatReply(
            text="".join(parts),
            done_reason=done.get("done_reason"),
            prompt_tokens=int(done.get("prompt_eval_count") or 0),
            output_tokens=int(done.get("eval_count") or 0),
        )

    # ── health ──────────────────────────────────────────────────────────────
    def health(self, timeout: float = 5.0) -> dict:
        """Reachability and model presence, without the server address."""
        info = {"ok": False, "engine": "ollama", "model": self.model,
                "model_available": None, "error": None}
        watch = _Watch(threading.Event(), self._clock() + 2 * timeout, self._clock)
        try:
            with watch:
                try:
                    _, resp = self._request("GET", "/api/tags", None, timeout, timeout, watch)
                    if resp.status != 200:
                        info["error"] = f"HTTP {resp.status}"
                        return info
                    data = json.loads(resp.read(_MAX_BODY))
                finally:
                    watch.kill()
            names = {m.get("name") for m in data.get("models", []) if isinstance(m, dict)}
            wanted = {self.model}
            if ":" not in self.model:
                wanted.add(self.model + ":latest")
            info["model_available"] = bool(names & wanted)
            info["ok"] = info["model_available"]
            if not info["ok"]:
                info["error"] = "model not found"
        except (OSError, http.client.HTTPException, EngineTimeout):
            info["error"] = "unreachable"
        except (ValueError, AttributeError, TypeError):
            info["error"] = "bad response"
        return info
