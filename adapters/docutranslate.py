"""Server-side adapter for the DocuTranslate REST API.

Checked against DocuTranslate 1.7.11 (``docutranslate/app.py``, router prefix
``/service``). Endpoints used:

* ``POST /service/translate``  JSON: ``file_name``, Base64 ``file_content``,
  ``payload``. The multipart variant ``/service/translate/file`` answered
  422 for every payload on 1.7.11 + FastAPI 0.168 (the form field is
  validated as the whole body), so it is not used.
* ``GET  /service/status/{task_id}``
* ``GET  /service/content/{task_id}/{file_type}``  JSON, Base64 ``content``
* ``POST /service/cancel/{task_id}``  400 when the task already finished
* ``POST /service/release/{task_id}`` 404 when unknown; cancels if running
* ``GET  /service/meta``  ``{"version": ...}``

Security and privacy rules (docs/v2/ARCHITECTURE.md):

* the LLM endpoint, model and concurrency come only from server config,
  never from the caller;
* engine task ids stay inside this module; callers get a random job id;
* nothing about the document (name, text, engine messages that may quote
  it) is logged or returned in error messages;
* ``release`` is idempotent and retried by :meth:`sweep` if the engine was
  unreachable, so engine-side temp files do not outlive the job.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field, fields
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import requests

from adapters.base import (
    AdapterError,
    DocumentAdapter,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    HealthInfo,
    InputTooLarge,
    JobNotFound,
    JobResult,
    JobState,
    JobStatus,
    ResultNotReady,
    TooManyJobs,
    UnsupportedInput,
)

log = logging.getLogger("interpres.adapters.docutranslate")

ENGINE_NAME = "docutranslate"

MIME_TYPES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
# OOXML files are ZIP containers.
_ZIP_MAGIC = b"PK\x03\x04"

# Options a caller may pass to start(). Everything else is server config.
ALLOWED_OPTIONS = frozenset({"to_lang", "custom_prompt", "glossary"})

MSG_ENGINE_FAILED = "Сервіс не зміг перекласти документ."
MSG_JOB_LOST = "Завдання втрачено сервісом перекладу (можливо, його перезапущено)."
MSG_JOB_TIMEOUT = "Переклад документа перевищив допустимий час і був зупинений."
MSG_RESULT_MISSING = "Сервіс не повернув результат потрібного формату."
MSG_RESULT_INVALID = "Сервіс повернув пошкоджений результат."


@dataclass
class DocuTranslateConfig:
    """Adapter settings. Keep real URLs in local config, not in Git."""

    base_url: str = "http://127.0.0.1:8010"
    # OpenAI-compatible endpoint DocuTranslate itself calls (e.g. Ollama /v1).
    llm_base_url: str = "http://127.0.0.1:11434/v1"
    llm_api_key: str = field(default="xx", repr=False)
    model: str = "translategemma:12b"
    to_lang: str = "Ukrainian"
    formats: Tuple[str, ...] = ("docx",)
    # Parallel LLM calls DocuTranslate makes for one job (its default is 30).
    concurrent: int = 1
    llm_timeout: int = 300
    llm_retry: int = 2
    temperature: float = 0.0
    chunk_size: Optional[int] = None
    thinking: Optional[str] = None
    custom_prompt: Optional[str] = None
    # HTTP between Interpres-Atom and DocuTranslate.
    connect_timeout: float = 5.0
    request_timeout: float = 60.0
    retries: int = 2
    retry_backoff: float = 0.5
    # Limits.
    max_upload_bytes: int = 50 * 1024 * 1024
    max_result_bytes: int = 100 * 1024 * 1024
    max_active_jobs: int = 4
    job_timeout: float = 3600.0
    # Fallback cleanup for jobs whose owner never came back (see sweep()).
    job_ttl: float = 1800.0
    result_suffix: str = "_uk"

    @classmethod
    def from_mapping(cls, data: Optional[Mapping[str, Any]]) -> "DocuTranslateConfig":
        data = dict(data or {})
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError("Unknown docutranslate config keys: " + ", ".join(unknown))
        if "formats" in data:
            data["formats"] = tuple(str(x).lower().lstrip(".") for x in data["formats"])
        cfg = cls(**data)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not re.match(r"^https?://", self.base_url or ""):
            raise ValueError("docutranslate.base_url must be an http(s) URL")
        if not re.match(r"^https?://", self.llm_base_url or ""):
            raise ValueError("docutranslate.llm_base_url must be an http(s) URL")
        bad = [f for f in self.formats if f not in MIME_TYPES]
        if bad:
            raise ValueError("Unsupported docutranslate formats: " + ", ".join(bad))
        if self.concurrent < 1 or self.max_active_jobs < 1:
            raise ValueError("concurrent and max_active_jobs must be >= 1")
        if self.retries < 0:
            raise ValueError("retries must be >= 0")


@dataclass
class _Job:
    job_id: str
    task_id: str
    fmt: str
    out_name: str
    started: float
    state: JobState = JobState.QUEUED
    progress: Optional[int] = None
    error: Optional[str] = None
    result_ready: bool = False
    # Set when the adapter itself decided the outcome (cancel, timeout, lost).
    final: bool = False
    release_pending: bool = False

    def snapshot(self) -> JobStatus:
        return JobStatus(
            state=self.state,
            progress=self.progress,
            stage=None,
            error=self.error,
            result_ready=self.result_ready,
        )


def _is_connect_failure(exc: BaseException) -> bool:
    """True if the TCP connection was never established (request not sent)."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(exc, requests.exceptions.ConnectionError):
        return False
    seen = set()
    cur: Any = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = type(cur).__name__
        if name in ("NewConnectionError", "ConnectTimeoutError", "NameResolutionError"):
            return True
        if name in ("ProtocolError", "RemoteDisconnected", "ReadTimeoutError"):
            return False
        nxt = getattr(cur, "reason", None)
        if nxt is None and getattr(cur, "args", None):
            nxt = cur.args[0] if isinstance(cur.args[0], BaseException) else None
        cur = nxt
    return False


def _endpoint(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    return parts[1] if len(parts) > 1 else (parts[0] if parts else "")


_SAFE_NAME_RE = re.compile(r"[^\w.\- ()]+", re.UNICODE)


def safe_output_name(original: str, fmt: str, suffix: str) -> str:
    base = os.path.basename((original or "").replace("\\", "/"))
    stem = os.path.splitext(base)[0]
    stem = _SAFE_NAME_RE.sub("_", stem).strip(" ._") or "document"
    return f"{stem[:100]}{suffix}.{fmt}"


class DocuTranslateAdapter(DocumentAdapter):
    name = ENGINE_NAME

    def __init__(self, config: DocuTranslateConfig,
                 session: Optional[requests.Session] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        config.validate()
        self.cfg = config
        self._http = session or requests.Session()
        # Never route internal traffic through an environment proxy.
        if session is None:
            self._http.trust_env = False
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._jobs: Dict[str, _Job] = {}

    # ------------------------------------------------------------------ HTTP

    def _url(self, path: str) -> str:
        return self.cfg.base_url.rstrip("/") + path

    def _request(self, method: str, path: str, *, idempotent: bool,
                 timeout: Optional[float] = None, **kwargs) -> requests.Response:
        """Send one request with bounded retries.

        Non-idempotent requests (start) are retried only when the connection
        was never established, so a job is never submitted twice.
        """
        attempts = self.cfg.retries + 1
        last: Optional[BaseException] = None
        for attempt in range(attempts):
            try:
                resp = self._http.request(
                    method, self._url(path),
                    timeout=(self.cfg.connect_timeout, timeout or self.cfg.request_timeout),
                    **kwargs,
                )
            except requests.exceptions.RequestException as exc:
                last = exc
                retry = _is_connect_failure(exc) or (
                    idempotent and isinstance(exc, (requests.exceptions.ConnectionError,
                                                    requests.exceptions.Timeout)))
                # Log the endpoint name only: no task ids, URLs or content.
                log.warning("docutranslate %s %s failed (%s), attempt %d/%d",
                            method, _endpoint(path), type(exc).__name__,
                            attempt + 1, attempts)
                if retry and attempt + 1 < attempts:
                    self._sleep(self.cfg.retry_backoff * (2 ** attempt))
                    continue
                if isinstance(exc, requests.exceptions.Timeout) and not _is_connect_failure(exc):
                    raise EngineTimeout() from None
                raise EngineUnavailable() from None
            if idempotent and resp.status_code in (502, 503, 504) and attempt + 1 < attempts:
                self._sleep(self.cfg.retry_backoff * (2 ** attempt))
                continue
            return resp
        raise EngineUnavailable() from last  # pragma: no cover

    @staticmethod
    def _json(resp: requests.Response) -> Dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            raise EngineRejected("Сервіс перекладу документів повернув некоректну відповідь.") from None
        if not isinstance(data, dict):
            raise EngineRejected("Сервіс перекладу документів повернув некоректну відповідь.")
        return data

    # ----------------------------------------------------------------- jobs

    def _get(self, job_id: str) -> _Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFound()
        return job

    def active_jobs(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if not j.state.terminal)

    def _build_payload(self, fmt: str, options: Mapping[str, Any]) -> Dict[str, Any]:
        cfg = self.cfg
        payload: Dict[str, Any] = {
            "workflow_type": fmt,
            "base_url": cfg.llm_base_url,
            "api_key": cfg.llm_api_key or "xx",
            "model_id": cfg.model,
            "to_lang": options.get("to_lang") or cfg.to_lang,
            "concurrent": cfg.concurrent,
            "timeout": cfg.llm_timeout,
            "retry": cfg.llm_retry,
            "temperature": cfg.temperature,
            "insert_mode": "replace",
            "system_proxy_enable": False,
            "glossary_generate_enable": False,
        }
        if cfg.chunk_size:
            payload["chunk_size"] = cfg.chunk_size
        if cfg.thinking:
            payload["thinking"] = cfg.thinking
        prompt = options.get("custom_prompt") or cfg.custom_prompt
        if prompt:
            payload["custom_prompt"] = str(prompt)
        glossary = options.get("glossary")
        if glossary:
            if not isinstance(glossary, Mapping):
                raise ValueError("glossary must be a mapping of source -> target")
            payload["glossary_dict"] = {str(k): str(v) for k, v in glossary.items()}
        return payload

    def start(self, data: bytes, filename: str,
              options: Optional[Mapping[str, Any]] = None) -> str:
        options = dict(options or {})
        unknown = set(options) - ALLOWED_OPTIONS
        if unknown:
            raise ValueError("Unsupported adapter options: " + ", ".join(sorted(unknown)))

        fmt = os.path.splitext(filename or "")[1].lower().lstrip(".")
        if fmt not in self.cfg.formats:
            raise UnsupportedInput()
        if not data:
            raise UnsupportedInput("Файл порожній.")
        if len(data) > self.cfg.max_upload_bytes:
            raise InputTooLarge()
        if not data.startswith(_ZIP_MAGIC):
            raise UnsupportedInput("Файл пошкоджений або не є документом Office.")

        with self._lock:
            active = sum(1 for j in self._jobs.values() if not j.state.terminal)
            if active >= self.cfg.max_active_jobs:
                raise TooManyJobs()
            job_id = secrets.token_urlsafe(18)
            # Reserve the slot while the upload is in flight.
            placeholder = _Job(job_id=job_id, task_id="", fmt=fmt,
                               out_name="", started=self._clock())
            self._jobs[job_id] = placeholder

        try:
            payload = self._build_payload(fmt, options)
            # The engine sees a neutral name; the original name stays here.
            resp = self._request(
                "POST", "/service/translate", idempotent=False,
                json={
                    "file_name": f"document.{fmt}",
                    "file_content": base64.b64encode(data).decode("ascii"),
                    "payload": payload,
                },
            )
            if resp.status_code == 429:
                raise TooManyJobs()
            if resp.status_code == 413:
                raise InputTooLarge()
            if resp.status_code != 200:
                log.warning("docutranslate start rejected: HTTP %d", resp.status_code)
                raise EngineRejected()
            body = self._json(resp)
            task_id = body.get("task_id")
            if not body.get("task_started") or not isinstance(task_id, str) or not task_id:
                log.warning("docutranslate start: task not started")
                raise EngineRejected()
        except BaseException:
            with self._lock:
                self._jobs.pop(job_id, None)
            raise

        with self._lock:
            placeholder.task_id = task_id
            placeholder.out_name = safe_output_name(filename, fmt, self.cfg.result_suffix)
            placeholder.state = JobState.RUNNING
            placeholder.progress = 0
        return job_id

    def _mark_final(self, job: _Job, state: JobState, error: Optional[str]) -> None:
        with self._lock:
            job.state = state
            job.error = error
            job.result_ready = False
            if job.progress is not None and job.progress >= 100:
                job.progress = 99
            job.final = True

    def status(self, job_id: str) -> JobStatus:
        job = self._get(job_id)
        if job.final or job.state.terminal:
            return job.snapshot()

        if self._clock() - job.started > self.cfg.job_timeout:
            self._engine_cancel(job)
            self._mark_final(job, JobState.FAILED, MSG_JOB_TIMEOUT)
            return job.snapshot()

        resp = self._request("GET", f"/service/status/{job.task_id}", idempotent=True)
        if resp.status_code == 404:
            self._mark_final(job, JobState.FAILED, MSG_JOB_LOST)
            return job.snapshot()
        if resp.status_code != 200:
            log.warning("docutranslate status: HTTP %d", resp.status_code)
            raise EngineRejected()
        body = self._json(resp)
        self._apply_engine_status(job, body)
        return job.snapshot()

    def _apply_engine_status(self, job: _Job, body: Mapping[str, Any]) -> None:
        status = body.get("status")
        if not isinstance(status, str):
            # Older versions have no "status" field; same rule as upstream.
            if body.get("is_processing"):
                status = "running"
            elif body.get("cancelled"):
                status = "cancelled"
            elif body.get("error_flag"):
                status = "error"
            elif body.get("download_ready"):
                status = "completed"
            else:
                status = "idle"

        raw = body.get("progress_percent")
        progress: Optional[int]
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            progress = max(0, min(int(raw), 99))
        else:
            progress = None

        with self._lock:
            if job.final:
                return
            if status == "running":
                job.state = JobState.RUNNING
                job.progress = progress
            elif status == "idle":
                job.state = JobState.QUEUED
                job.progress = None
            elif status == "cancelled":
                job.state = JobState.CANCELLED
                job.result_ready = False
            elif status == "error":
                job.state = JobState.FAILED
                job.error = MSG_ENGINE_FAILED
                job.result_ready = False
            elif status == "completed" and body.get("download_ready"):
                downloads = body.get("downloads") or {}
                if job.fmt in downloads:
                    job.state = JobState.SUCCEEDED
                    job.progress = 100
                    job.result_ready = True
                else:
                    job.state = JobState.FAILED
                    job.error = MSG_RESULT_MISSING
                    job.final = True
            else:
                log.warning("docutranslate status: unknown state")
                job.state = JobState.RUNNING
                job.progress = progress

    def result(self, job_id: str) -> JobResult:
        job = self._get(job_id)
        if job.state != JobState.SUCCEEDED:
            st = self.status(job_id)
            if st.state != JobState.SUCCEEDED:
                raise ResultNotReady()

        resp = self._request("GET", f"/service/content/{job.task_id}/{job.fmt}",
                             idempotent=True)
        if resp.status_code == 404:
            self._mark_final(job, JobState.FAILED, MSG_RESULT_MISSING)
            raise JobNotFound(MSG_RESULT_MISSING)
        if resp.status_code != 200:
            log.warning("docutranslate content: HTTP %d", resp.status_code)
            raise EngineRejected()
        body = self._json(resp)
        content = body.get("content")
        if not isinstance(content, str):
            raise EngineRejected(MSG_RESULT_INVALID)
        if len(content) * 3 // 4 > self.cfg.max_result_bytes:
            raise EngineRejected("Результат перевищує допустимий розмір.")
        try:
            data = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError):
            raise EngineRejected(MSG_RESULT_INVALID) from None
        if not data.startswith(_ZIP_MAGIC):
            raise EngineRejected(MSG_RESULT_INVALID)
        return JobResult(data=data, mime=MIME_TYPES[job.fmt], filename=job.out_name)

    def _engine_cancel(self, job: _Job) -> bool:
        try:
            resp = self._request("POST", f"/service/cancel/{job.task_id}", idempotent=True)
        except AdapterError:
            return False
        # 400: already finished, 404: unknown. Both mean nothing is running.
        return resp.status_code in (200, 400, 404)

    def cancel(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None or job.state.terminal:
            return
        self._engine_cancel(job)
        self._mark_final(job, JobState.CANCELLED, None)

    def release(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return
        if self._engine_release(job):
            with self._lock:
                self._jobs.pop(job_id, None)
        else:
            with self._lock:
                job.release_pending = True
                if not job.state.terminal:
                    job.state = JobState.CANCELLED
                    job.final = True

    def _engine_release(self, job: _Job) -> bool:
        try:
            resp = self._request("POST", f"/service/release/{job.task_id}", idempotent=True)
        except AdapterError:
            log.warning("docutranslate release failed, will retry")
            return False
        if resp.status_code in (200, 404):
            return True
        log.warning("docutranslate release: HTTP %d, will retry", resp.status_code)
        return False

    def sweep(self) -> int:
        """Release expired jobs and retry failed releases. Returns released count.

        Call periodically from the web layer (TTL fallback for lost sessions).
        """
        now = self._clock()
        with self._lock:
            due = [j for j in self._jobs.values()
                   if j.task_id and (j.release_pending or now - j.started > self.cfg.job_ttl)]
        released = 0
        for job in due:
            if self._engine_release(job):
                with self._lock:
                    self._jobs.pop(job.job_id, None)
                released += 1
            else:
                with self._lock:
                    job.release_pending = True
        return released

    def release_all(self) -> None:
        """Release every known job (shutdown)."""
        with self._lock:
            ids = list(self._jobs)
        for job_id in ids:
            self.release(job_id)

    def health(self) -> HealthInfo:
        try:
            resp = self._request("GET", "/service/meta", idempotent=True,
                                 timeout=min(self.cfg.request_timeout, 10.0))
        except AdapterError as exc:
            return HealthInfo(ok=False, engine=self.name, error=exc.message)
        if resp.status_code != 200:
            return HealthInfo(ok=False, engine=self.name,
                              error=f"HTTP {resp.status_code}")
        try:
            version = self._json(resp).get("version")
        except AdapterError as exc:
            return HealthInfo(ok=False, engine=self.name, error=exc.message)
        return HealthInfo(
            ok=True, engine=self.name,
            version=str(version) if version is not None else None,
            details={"active_jobs": self.active_jobs(),
                     "formats": list(self.cfg.formats)},
        )
