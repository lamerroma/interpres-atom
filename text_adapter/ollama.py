"""Minimal client for the local Ollama ``/api/chat`` endpoint.

Transport is the standard library ``http.client`` on purpose:

* it goes only to the configured host and port: no proxy from the
  environment (``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY``), no redirects
  (a 3xx answer is an error), no ``.netrc`` credentials;
* the adapter owns the socket, so cancellation and the total deadline are
  enforced from a watcher thread by shutting the socket down.  This also
  interrupts a request that is still waiting for headers, a stalled peer and
  a line that never ends.  Closing the connection is how Ollama is told to
  stop generating; whether the GPU is freed at once must be confirmed with
  the live test (docs/v2/adapters/TEXT.md).

Every request is streamed, also when only the final text is needed, so a
stop does not wait for the model to finish.  ``done_reason == "length"``
(output cut by ``num_predict``) is reported, so a truncated translation is
never returned as complete.

No text, prompt or response is logged; log lines carry only codes.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit

from text_adapter.errors import (
    Cancelled,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    TranslationFailed,
)

log = logging.getLogger("translator.text_adapter")

_MAX_LINE = 1 << 20          # one NDJSON line from Ollama
_MAX_BODY = 4 << 20          # /api/tags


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
        self.conn: Optional[http.client.HTTPConnection] = None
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
        conn = self.conn
        sock = getattr(conn, "sock", None) if conn is not None else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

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
        self.total_timeout = float(total_timeout or 2 * read_timeout)
        self._clock = clock

    # ── transport ───────────────────────────────────────────────────────────
    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        cls = (http.client.HTTPSConnection if self.scheme == "https"
               else http.client.HTTPConnection)
        return cls(self.hostname, self.port, timeout=timeout)

    def _request(self, conn, method: str, path: str, body: Optional[bytes],
                 read_timeout: float):
        conn.connect()                      # bounded by connect timeout
        conn.sock.settimeout(read_timeout)  # then per-recv read timeout
        headers = {"Accept": "application/x-ndjson, application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, self.prefix + path, body=body, headers=headers)
        return conn.getresponse()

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
        conn = self._connection(self.connect_timeout)
        watch = _Watch(cancel, self._clock() + self.total_timeout, self._clock)
        watch.conn = conn
        with watch:
            try:
                resp = self._request(conn, "POST", "/api/chat", body, self.read_timeout)
                watch.check()
                self._check_status(resp.status)
                return self._collect(resp, on_token, watch)
            except (Cancelled, EngineTimeout, EngineRejected, EngineUnavailable,
                    TranslationFailed):
                watch.check()
                raise
            except socket.timeout as e:
                watch.check()
                raise EngineTimeout() from e
            except Exception as e:
                # OSError, HTTPException, or what http.client raises when the
                # watcher closes the connection under it (ValueError,
                # AttributeError): report why it was closed, else unavailable.
                watch.check()
                log.warning("Ollama chat transport error: %s", type(e).__name__)
                raise EngineUnavailable() from e
            finally:
                watch.kill()

    @staticmethod
    def _check_status(status: int) -> None:
        if status == 200:
            return
        log.warning("Ollama chat HTTP %s", status)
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
                log.warning("Ollama stream reported an error")
                raise EngineRejected()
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
        conn = self._connection(timeout)
        try:
            resp = self._request(conn, "GET", "/api/tags", None, timeout)
            if resp.status != 200:
                info["error"] = f"HTTP {resp.status}"
                return info
            data = json.loads(resp.read(_MAX_BODY))
            names = {m.get("name") for m in data.get("models", []) if isinstance(m, dict)}
            wanted = {self.model}
            if ":" not in self.model:
                wanted.add(self.model + ":latest")
            info["model_available"] = bool(names & wanted)
            info["ok"] = info["model_available"]
            if not info["ok"]:
                info["error"] = "model not found"
        except (OSError, http.client.HTTPException):
            info["error"] = "unreachable"
        except (ValueError, AttributeError):
            info["error"] = "bad response"
        finally:
            conn.close()
        return info
