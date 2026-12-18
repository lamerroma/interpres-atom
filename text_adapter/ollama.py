"""Minimal client for the local Ollama ``/api/chat`` endpoint.

Every request is streamed, also when the caller only needs the final text:

* cancellation is checked between stream chunks and closes the connection,
  which makes Ollama stop generating, so a stopped job frees the GPU at once
  (a non-streamed request keeps the GPU busy until the model finishes);
* the read timeout applies to the gap between chunks, and a separate total
  deadline bounds one call;
* ``done_reason == "length"`` (output cut by ``num_predict``) is reported, so
  a truncated translation is never returned as complete.

No text, prompt or response is logged; log lines carry only sizes, codes
and timings.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import requests

from text_adapter.errors import (
    Cancelled,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    TranslationFailed,
)

log = logging.getLogger("translator.text_adapter")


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


class OllamaChatClient:
    def __init__(self, base_url: str, model: str, *,
                 temperature: float = 0.1, num_predict: int = 4096,
                 connect_timeout: float = 10.0, read_timeout: float = 180.0,
                 total_timeout: Optional[float] = None,
                 session: Optional[requests.Session] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.host = native_host(base_url)
        self.model = model
        self.temperature = float(temperature)
        self.num_predict = int(num_predict)
        self.connect_timeout = float(connect_timeout)
        self.read_timeout = float(read_timeout)
        self.total_timeout = float(total_timeout or 2 * read_timeout)
        self._http = session or requests
        self._clock = clock

    # ── chat ────────────────────────────────────────────────────────────────
    def chat(self, prompt: str, cancel: threading.Event,
             on_token: Optional[Callable[[str], None]] = None) -> ChatReply:
        """Send one user message and collect the streamed answer.

        Raises :class:`Cancelled` if ``cancel`` is set, or a
        :class:`TextAdapterError` subclass on failure.
        """
        if cancel.is_set():
            raise Cancelled()
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "options": {
                "temperature": self.temperature,
                "num_predict": self.num_predict,
            },
        }
        started = self._clock()
        try:
            resp = self._http.post(
                f"{self.host}/api/chat", json=body, stream=True,
                timeout=(self.connect_timeout, self.read_timeout),
            )
        except requests.exceptions.ConnectTimeout as e:
            raise EngineUnavailable() from e
        except requests.exceptions.Timeout as e:
            raise EngineTimeout() from e
        except requests.exceptions.RequestException as e:
            raise EngineUnavailable() from e

        try:
            if resp.status_code != 200:
                log.warning("Ollama chat HTTP %s", resp.status_code)
                if resp.status_code == 404:
                    raise EngineRejected("Модель перекладу не знайдена на сервері. "
                                         "Зверніться до адміністратора.")
                if resp.status_code >= 500:
                    raise EngineUnavailable()
                raise EngineRejected()
            return self._collect(resp, cancel, on_token, started)
        finally:
            resp.close()

    def _collect(self, resp, cancel, on_token, started) -> ChatReply:
        parts: list[str] = []
        done = None
        try:
            for line in resp.iter_lines():
                if cancel.is_set():
                    raise Cancelled()
                if self._clock() - started > self.total_timeout:
                    raise EngineTimeout()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except (ValueError, TypeError):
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
                if data.get("done") is True:
                    done = data
                    break
        except requests.exceptions.Timeout as e:
            raise EngineTimeout() from e
        except requests.exceptions.RequestException as e:
            raise EngineUnavailable() from e
        if cancel.is_set():
            raise Cancelled()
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
        try:
            resp = self._http.get(f"{self.host}/api/tags", timeout=timeout)
            if resp.status_code != 200:
                info["error"] = f"HTTP {resp.status_code}"
                return info
            names = {m.get("name") for m in resp.json().get("models", [])
                     if isinstance(m, dict)}
            wanted = {self.model}
            if ":" not in self.model:
                wanted.add(self.model + ":latest")
            info["model_available"] = bool(names & wanted)
            info["ok"] = info["model_available"]
            if not info["ok"]:
                info["error"] = "model not found"
        except requests.exceptions.RequestException:
            info["error"] = "unreachable"
        except ValueError:
            info["error"] = "bad response"
        return info
