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
* HTTP redirects are never followed, every response body is read as a
  stream with a hard size cap, and OOXML structure is checked both ways;
* the engine's file is only a source of translated texts:
  they are written into the original package (``adapters/ooxml_merge.py``, ``docx_merge.py``),
  so formulas, numbers, formatting and structure are the original ones;
* cancel and release are reported as done only after the engine confirmed
  them; until then they stay pending and :meth:`sweep` retries them.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import logging
import os
import re
import secrets
import threading
import time
import zipfile
from dataclasses import dataclass, field, fields
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import requests

import ooxml_limits
from adapters import ooxml_merge
from adapters.base import (
    AdapterError,
    DocumentAdapter,
    EngineNotConfigured,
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
# Part every valid OOXML package of the format must contain.
MAIN_PARTS = {
    "docx": "word/document.xml",
    "xlsx": "xl/workbook.xml",
    "pptx": "ppt/presentation.xml",
}
_ZIP_MAGIC = b"PK\x03\x04"

# Options a caller may pass to start(). Everything else is server config.
# ``from_lang`` is not sent to the engine: the number check uses it.
ALLOWED_OPTIONS = frozenset({"to_lang", "from_lang", "custom_prompt", "glossary"})

# Cap for small control responses (start, status, cancel, release, meta).
CONTROL_MAX_BYTES = 1024 * 1024
_READ_CHUNK = 64 * 1024
_TREE_MARGIN = 16 * 1024 * 1024

STAGE_CANCELLING = "cancelling"
STAGE_RELEASING = "releasing"

MSG_ENGINE_FAILED = "Сервіс не зміг перекласти документ."
MSG_JOB_LOST = "Завдання втрачено сервісом перекладу (можливо, його перезапущено)."
MSG_JOB_TIMEOUT = "Переклад документа перевищив допустимий час і був зупинений."
MSG_RESULT_MISSING = "Сервіс не повернув результат потрібного формату."
MSG_RESULT_INVALID = "Сервіс повернув пошкоджений результат."
MSG_RESULT_TOO_LARGE = "Результат перевищує допустимий розмір."
MSG_BAD_RESPONSE = "Сервіс перекладу документів повернув некоректну відповідь."
MSG_STRUCTURE = ("Структура перекладеного файлу не збігається з оригіналом. "
                 "Результат не видано.")
MSG_INPUT_INVALID = "Файл пошкоджений або не є документом Office."
MSG_FORMULAS = ("Формули цієї книги обчислюють адреси комірок (наприклад, INDIRECT) або мають "
                "нестандартний запис, тому неможливо визначити, які тексти на них впливають. "
                "Щоб переклад не змінив результати обчислень, документ не перекладено.")
MSG_UNTRANSLATED = ("Мовна модель не переклала частину документа (фрагментів: {n}). "
                    "Результат не видано, щоб не підмінити переклад оригіналом. "
                    "Спробуйте пізніше.")
MSG_UNVERIFIED = ("Сервіс перекладу не підтвердив, що документ перекладено повністю. "
                  "Результат не видано.")


@dataclass
class DocuTranslateConfig:
    """Adapter settings. Keep real URLs in local config, not in Git."""

    base_url: str = "http://127.0.0.1:8010"
    # OpenAI-compatible endpoint DocuTranslate itself calls: the Ollama Gateway.
    # Required, without a default: a default would be a way around the gateway.
    llm_base_url: str = ""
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
    # Sum of declared uncompressed part sizes allowed in an OOXML package.
    max_unpacked_bytes: int = 512 * 1024 * 1024
    max_active_jobs: int = 4
    # Wall-clock limit for an active job, counted from start(). After it the
    # job is cancelled in the engine and reported as failed.
    job_timeout: float = 3600.0
    # How long a finished job (result, error or cancel) may wait for its owner
    # before sweep() releases it. Counted from the moment it finished.
    result_ttl: float = 900.0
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
        if self.job_timeout <= 0 or self.result_ttl <= 0:
            raise ValueError("job_timeout and result_ttl must be > 0")
        if self.max_upload_bytes <= 0 or self.max_result_bytes <= 0:
            raise ValueError("size limits must be > 0")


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
    finished_at: Optional[float] = None
    # "user" or "timeout" once a cancel was requested; the job becomes
    # terminal only after the engine confirmed it.
    cancel_reason: Optional[str] = None
    # release() was called but the engine has not confirmed it yet.
    release_pending: bool = False
    # XLSX/PPTX: the original package, needed to build the result (RAM only,
    # dropped with the job or as soon as it cannot succeed any more).
    source: Optional[bytes] = field(default=None, repr=False)
    langs: Tuple[str, str] = ("", "")
    # estimated size of the parsed original; bounds the engine's file
    tree: int = 0

    def snapshot(self) -> JobStatus:
        stage = None
        if not self.state.terminal and self.cancel_reason:
            stage = STAGE_CANCELLING
        elif self.release_pending:
            stage = STAGE_RELEASING
        return JobStatus(
            state=self.state,
            progress=self.progress,
            stage=stage,
            error=self.error,
            result_ready=self.result_ready and not self.release_pending,
        )


@dataclass(frozen=True)
class _Reply:
    status_code: int
    body: bytes = field(repr=False)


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


def is_valid_ooxml(data: bytes, fmt: str, max_unpacked: int) -> bool:
    """Cheap structural check of an OOXML package without unpacking it."""
    if not data.startswith(_ZIP_MAGIC):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError):
        return False
    names = {i.filename for i in infos}
    if "[Content_Types].xml" not in names or MAIN_PARTS[fmt] not in names:
        return False
    if any(i.filename.startswith("/") or ".." in i.filename.split("/") for i in infos):
        return False
    return sum(i.file_size for i in infos) <= max_unpacked


def _int(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def completion_problem(body: Mapping[str, Any]) -> Optional[str]:
    """Why a "completed" task must not count as a full translation, or None.

    DocuTranslate (checked on 1.7.6 and 1.7.11) marks a task completed even
    when model calls failed and keeps the source text for those segments.
    Its ``statistics`` (set in the same update as ``download_ready``) are the
    only signal, so they are required: missing or malformed statistics, a
    malformed counter or any unresolved error fail the job (fail closed).
    """
    stats = body.get("statistics")
    if not isinstance(stats, Mapping):
        return MSG_UNVERIFIED
    translation = stats.get("translation")
    if not isinstance(translation, Mapping):
        return MSG_UNVERIFIED
    unresolved = 0
    for part in ("translation", "glossary", "total"):
        section = stats.get(part)
        if section is None and part != "translation":
            continue                       # glossary/total may be absent or null
        if not isinstance(section, Mapping):
            return MSG_UNVERIFIED
        errors = _int(section.get("unresolved_errors"))
        requests_made = _int(section.get("request_count"))
        if errors is None or errors < 0 or requests_made is None or requests_made < 0:
            return MSG_UNVERIFIED
        rate = section.get("unresolved_error_rate", 0)
        if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate != rate:
            return MSG_UNVERIFIED
        if errors > 0 or rate > 0:
            unresolved = max(unresolved, errors, 1)
    if unresolved:
        return MSG_UNTRANSLATED.format(n=unresolved)
    return None


class DocuTranslateAdapter(DocumentAdapter):
    name = ENGINE_NAME

    def __init__(self, config: DocuTranslateConfig,
                 session: Optional[requests.Session] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 llm_check: Optional[Callable[[], bool]] = None):
        """``llm_check`` is asked before every job whether ``llm_base_url`` is
        an approved address (the shared gateway); if not, nothing is sent."""
        config.validate()
        self.cfg = config
        self._http = session or requests.Session()
        if session is None:
            # Never route internal traffic through an environment proxy.
            self._http.trust_env = False
        self._clock = clock
        self._sleep = sleep
        self._llm_check = llm_check
        # Encoding a document for the engine and unpacking its result take
        # several times the file size; one at a time keeps that peak bounded.
        self._bulk = threading.Lock()
        self._lock = threading.Lock()
        self._jobs: Dict[str, _Job] = {}

    # ------------------------------------------------------------------ HTTP

    def _url(self, path: str) -> str:
        return self.cfg.base_url.rstrip("/") + path

    @staticmethod
    def _read_capped(resp: requests.Response, max_bytes: int) -> bytes:
        """Read a streamed body, aborting as soon as it exceeds ``max_bytes``.

        Works for chunked responses and responses without Content-Length.
        """
        declared = resp.headers.get("Content-Length")
        if declared is not None:
            try:
                too_big = int(declared) > max_bytes
            except ValueError:
                too_big = False
            if too_big:
                raise EngineRejected(MSG_RESULT_TOO_LARGE)
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=_READ_CHUNK):
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                raise EngineRejected(MSG_RESULT_TOO_LARGE)
            buf += chunk
        return bytes(buf)

    def _request(self, method: str, path: str, *, idempotent: bool,
                 max_bytes: int = CONTROL_MAX_BYTES,
                 timeout: Optional[float] = None, **kwargs) -> _Reply:
        """Send one request with bounded retries and a capped streamed body.

        Non-idempotent requests (start) are retried only when the connection
        was never established, so a job is never submitted twice. Redirects
        are not followed: the request body must reach only the configured
        engine.
        """
        attempts = self.cfg.retries + 1
        for attempt in range(attempts):
            resp = None
            try:
                resp = self._http.request(
                    method, self._url(path),
                    timeout=(self.cfg.connect_timeout, timeout or self.cfg.request_timeout),
                    allow_redirects=False, stream=True,
                    **kwargs,
                )
                code = resp.status_code
                if 300 <= code < 400:
                    log.warning("docutranslate %s: refused redirect HTTP %d",
                                _endpoint(path), code)
                    raise EngineRejected()
                if idempotent and code in (502, 503, 504) and attempt + 1 < attempts:
                    self._sleep(self.cfg.retry_backoff * (2 ** attempt))
                    continue
                return _Reply(code, self._read_capped(resp, max_bytes))
            except requests.exceptions.RequestException as exc:
                connect_failed = _is_connect_failure(exc)
                retry = connect_failed or (
                    idempotent and isinstance(exc, (requests.exceptions.ConnectionError,
                                                    requests.exceptions.Timeout)))
                # Log the endpoint name only: no task ids, URLs or content.
                log.warning("docutranslate %s %s failed (%s), attempt %d/%d",
                            method, _endpoint(path), type(exc).__name__,
                            attempt + 1, attempts)
                if retry and attempt + 1 < attempts:
                    self._sleep(self.cfg.retry_backoff * (2 ** attempt))
                    continue
                if isinstance(exc, requests.exceptions.Timeout) and not connect_failed:
                    raise EngineTimeout() from None
                raise EngineUnavailable() from None
            finally:
                if resp is not None:
                    resp.close()
        raise EngineUnavailable()  # pragma: no cover

    @staticmethod
    def _json(reply: _Reply) -> Dict[str, Any]:
        try:
            data = json.loads(reply.body)
        except ValueError:
            raise EngineRejected(MSG_BAD_RESPONSE) from None
        if not isinstance(data, dict):
            raise EngineRejected(MSG_BAD_RESPONSE)
        return data

    # ----------------------------------------------------------------- jobs

    def _get(self, job_id: str) -> _Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFound()
        return job

    def active_jobs(self) -> int:
        """Jobs that may still occupy the engine (incl. unconfirmed cancels)."""
        with self._lock:
            return sum(1 for j in self._jobs.values() if not j.state.terminal)

    def _build_payload(self, fmt: str, options: Mapping[str, Any],
                       llm_api_key: Optional[str] = None,
                       model: Optional[str] = None) -> Dict[str, Any]:
        cfg = self.cfg
        payload: Dict[str, Any] = {
            "workflow_type": fmt,
            "base_url": cfg.llm_base_url,
            "api_key": llm_api_key or cfg.llm_api_key or "xx",
            "model_id": model or cfg.model,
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
              options: Optional[Mapping[str, Any]] = None, *,
              llm_api_key: Optional[str] = None,
              model: Optional[str] = None) -> str:
        """``llm_api_key`` is set by the server only (never from the caller's
        options): the per-job Ollama Gateway credential
        ``<token>:<owner>:<job>:file``, so the engine's model calls wait in the
        shared gateway queue under this user's and job's labels.

        ``model`` (server only too) is the model of this job, ``cfg.model`` by
        default.  The engine gets it once, with the job, so a later change of
        the setting does not touch running jobs."""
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
        if not is_valid_ooxml(data, fmt, self.cfg.max_unpacked_bytes):
            raise UnsupportedInput(MSG_INPUT_INVALID)
        if self._llm_check is not None and not self._llm_check():
            log.error("docutranslate: llm_base_url is not this Ollama Gateway "
                      "(or it does not answer); document refused")
            raise EngineNotConfigured()
        payload = self._build_payload(fmt, options, llm_api_key, model)
        with self._bulk:
            return self._start(data, filename, fmt, options, payload)

    def _tree(self, data: bytes) -> Optional[int]:
        try:
            return ooxml_limits.inspect(data, self.cfg.max_unpacked_bytes).tree
        except (ooxml_limits.BadPackage, ooxml_limits.TooLarge):
            return None

    def _start(self, data: bytes, filename: str, fmt: str,
               options: Mapping[str, Any], payload: Dict[str, Any]) -> str:
        source = None
        tree = self._tree(data)
        if tree is None:
            raise UnsupportedInput(MSG_INPUT_INVALID)
        if fmt in ooxml_merge.FORMATS:
            source = data
            try:
                data = ooxml_merge.prepare(source, fmt)
            except ooxml_merge.UnsafeFormulas:
                raise UnsupportedInput(MSG_FORMULAS) from None
            except ooxml_merge.Mismatch:
                raise UnsupportedInput(MSG_INPUT_INVALID) from None

        with self._lock:
            active = sum(1 for j in self._jobs.values() if not j.state.terminal)
            if active >= self.cfg.max_active_jobs:
                raise TooManyJobs()
            job_id = secrets.token_urlsafe(18)
            # Reserve the slot while the upload is in flight.
            job = _Job(job_id=job_id, task_id="", fmt=fmt,
                       out_name="", started=self._clock(), tree=tree)
            self._jobs[job_id] = job

        try:
            # The engine sees a neutral name; the original name stays here.
            reply = self._request(
                "POST", "/service/translate", idempotent=False,
                json={
                    "file_name": f"document.{fmt}",
                    "file_content": base64.b64encode(data).decode("ascii"),
                    "payload": payload,
                },
            )
            if reply.status_code == 429:
                raise TooManyJobs()
            if reply.status_code == 413:
                raise InputTooLarge()
            if reply.status_code != 200:
                log.warning("docutranslate start rejected: HTTP %d", reply.status_code)
                raise EngineRejected()
            body = self._json(reply)
            task_id = body.get("task_id")
            if not body.get("task_started") or not isinstance(task_id, str) or not task_id:
                log.warning("docutranslate start: task not started")
                raise EngineRejected()
        except BaseException:
            with self._lock:
                self._jobs.pop(job_id, None)
            raise

        with self._lock:
            job.task_id = task_id
            job.out_name = safe_output_name(filename, fmt, self.cfg.result_suffix)
            job.source = source
            job.langs = (str(options.get("from_lang") or ""), payload["to_lang"])
            job.state = JobState.RUNNING
            job.progress = 0
        return job_id

    # -------------------------------------------------------- state changes

    def _finish(self, job: _Job, state: JobState, error: Optional[str] = None) -> None:
        """Move a job to a terminal state (caller must not hold the lock)."""
        with self._lock:
            if job.state.terminal:
                return
            job.state = state
            job.error = error
            if state != JobState.SUCCEEDED:
                job.result_ready = False
                job.source = None
                if job.progress is not None and job.progress >= 100:
                    job.progress = 99
            job.finished_at = self._clock()

    def _try_cancel(self, job: _Job) -> bool:
        """Ask the engine to stop the job. Terminal only once confirmed."""
        try:
            reply = self._request("POST", f"/service/cancel/{job.task_id}", idempotent=True)
        except AdapterError:
            log.warning("docutranslate cancel not confirmed, will retry")
            return False
        # 200: cancel sent; 400: nothing running any more; 404: engine has no
        # such task. In every case nothing keeps running for this job.
        if reply.status_code not in (200, 400, 404):
            log.warning("docutranslate cancel: HTTP %d, will retry", reply.status_code)
            return False
        if reply.status_code == 200 and not self._engine_stopped(job):
            # Cancel was accepted but the worker has not stopped yet.
            return False
        if job.cancel_reason == "timeout":
            self._finish(job, JobState.FAILED, MSG_JOB_TIMEOUT)
        else:
            self._finish(job, JobState.CANCELLED)
        return True

    def _engine_stopped(self, job: _Job) -> bool:
        """True once the engine reports that nothing runs for this task."""
        try:
            reply = self._request("GET", f"/service/status/{job.task_id}", idempotent=True)
        except AdapterError:
            return False
        if reply.status_code == 404:
            return True
        if reply.status_code != 200:
            return False
        try:
            body = self._json(reply)
        except AdapterError:
            return False
        return body.get("is_processing") is False

    def _request_cancel(self, job: _Job, reason: str) -> None:
        with self._lock:
            if job.state.terminal:
                return
            if job.cancel_reason is None:
                job.cancel_reason = reason
                job.result_ready = False
        self._try_cancel(job)

    # ------------------------------------------------------------- contract

    def status(self, job_id: str) -> JobStatus:
        job = self._get(job_id)
        if job.state.terminal or job.release_pending:
            return job.snapshot()
        if job.cancel_reason:
            self._try_cancel(job)
            return job.snapshot()
        if self._clock() - job.started > self.cfg.job_timeout:
            self._request_cancel(job, "timeout")
            return job.snapshot()

        reply = self._request("GET", f"/service/status/{job.task_id}", idempotent=True)
        if reply.status_code == 404:
            self._finish(job, JobState.FAILED, MSG_JOB_LOST)
            return job.snapshot()
        if reply.status_code != 200:
            log.warning("docutranslate status: HTTP %d", reply.status_code)
            raise EngineRejected()
        self._apply_engine_status(job, self._json(reply))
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

        if status == "cancelled":
            self._finish(job, JobState.CANCELLED)
        elif status == "error":
            self._finish(job, JobState.FAILED, MSG_ENGINE_FAILED)
        elif status == "completed" and body.get("download_ready"):
            downloads = body.get("downloads") or {}
            problem = completion_problem(body)
            if problem:
                self._finish(job, JobState.FAILED, problem)
            elif job.fmt in downloads:
                with self._lock:
                    if job.state.terminal or job.cancel_reason:
                        return
                    job.progress = 100
                    job.result_ready = True
                self._finish(job, JobState.SUCCEEDED)
            else:
                self._finish(job, JobState.FAILED, MSG_RESULT_MISSING)
        else:
            if status not in ("running", "idle"):
                log.warning("docutranslate status: unknown state")
            with self._lock:
                if job.state.terminal:
                    return
                if status == "idle":
                    job.state, job.progress = JobState.QUEUED, None
                else:
                    job.state, job.progress = JobState.RUNNING, progress

    def result(self, job_id: str) -> JobResult:
        job = self._get(job_id)
        if job.release_pending:
            raise JobNotFound()
        if job.state != JobState.SUCCEEDED:
            if self.status(job_id).state != JobState.SUCCEEDED:
                raise ResultNotReady()

        with self._bulk:
            return self._fetch(job)

    def _fetch(self, job: _Job) -> JobResult:
        # Base64 of max_result_bytes plus room for the small JSON envelope.
        limit = (self.cfg.max_result_bytes + 2) // 3 * 4 + 64 * 1024
        reply = self._request("GET", f"/service/content/{job.task_id}/{job.fmt}",
                              idempotent=True, max_bytes=limit)
        if reply.status_code == 404:
            raise JobNotFound(MSG_RESULT_MISSING)
        if reply.status_code != 200:
            log.warning("docutranslate content: HTTP %d", reply.status_code)
            raise EngineRejected()
        body = self._json(reply)
        del reply
        content = body.pop("content", None)
        if not isinstance(content, str):
            raise EngineRejected(MSG_RESULT_INVALID)
        if len(content) // 4 * 3 > self.cfg.max_result_bytes:
            raise EngineRejected(MSG_RESULT_TOO_LARGE)
        try:
            data = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError):
            raise EngineRejected(MSG_RESULT_INVALID) from None
        del content
        if len(data) > self.cfg.max_result_bytes:
            raise EngineRejected(MSG_RESULT_TOO_LARGE)
        if not is_valid_ooxml(data, job.fmt, self.cfg.max_unpacked_bytes):
            raise EngineRejected(MSG_RESULT_INVALID)
        # the caller reserved RAM for a document like the original
        tree = self._tree(data)
        if tree is None or tree > 2 * job.tree + _TREE_MARGIN:
            raise EngineRejected(MSG_RESULT_TOO_LARGE)
        warnings: Tuple[str, ...] = ()
        verdict = "complete"
        if job.fmt in ooxml_merge.FORMATS:
            source = job.source
            if source is None:                 # released or cancelled meanwhile
                raise JobNotFound()
            try:
                merged = ooxml_merge.merge(source, data, job.fmt, *job.langs)
            except ooxml_merge.Mismatch:
                log.warning("docutranslate result: structure differs from the source")
                raise EngineRejected(MSG_STRUCTURE) from None
            data, warnings, verdict = merged.data, merged.warnings, merged.status
            if len(data) > self.cfg.max_result_bytes:
                raise EngineRejected(MSG_RESULT_TOO_LARGE)
        return JobResult(data=data, mime=MIME_TYPES[job.fmt], filename=job.out_name,
                         warnings=warnings, status=verdict)

    def cancel(self, job_id: str) -> None:
        """Request cancellation. Idempotent; never raises for engine errors.

        Until the engine confirms, :meth:`status` reports the last known
        state with ``stage="cancelling"`` and keeps retrying.
        """
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return
        self._request_cancel(job, "user")

    def release(self, job_id: str) -> None:
        """Free the job here and in the engine. Idempotent.

        If the engine does not confirm, the job stays tracked as
        ``release_pending`` (its result is no longer served) and
        :meth:`sweep` retries.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            if not job.state.terminal and job.cancel_reason is None:
                job.cancel_reason = "user"
            job.release_pending = True
            job.result_ready = False
            job.source = None
        self._retry_release(job)

    def _retry_release(self, job: _Job) -> bool:
        try:
            reply = self._request("POST", f"/service/release/{job.task_id}", idempotent=True)
        except AdapterError:
            log.warning("docutranslate release not confirmed, will retry")
            return False
        if reply.status_code not in (200, 404):
            log.warning("docutranslate release: HTTP %d, will retry", reply.status_code)
            return False
        # The engine cancels a running task before releasing it.
        with self._lock:
            self._jobs.pop(job.job_id, None)
            if not job.state.terminal:
                job.state = JobState.CANCELLED
                job.finished_at = self._clock()
        return True

    def sweep(self) -> int:
        """Housekeeping; call periodically from the web layer.

        * retries unconfirmed releases and cancels;
        * cancels active jobs that exceeded ``job_timeout``;
        * releases finished jobs not collected within ``result_ttl``
          (TTL counts from the moment the job finished, so an active job is
          never released by TTL).

        Returns the number of jobs released.
        """
        now = self._clock()
        with self._lock:
            jobs = [j for j in self._jobs.values() if j.task_id]
        released = 0
        for job in jobs:
            if job.release_pending:
                released += self._retry_release(job)
            elif not job.state.terminal:
                if job.cancel_reason:
                    self._try_cancel(job)
                elif now - job.started > self.cfg.job_timeout:
                    self._request_cancel(job, "timeout")
            elif job.finished_at is not None and now - job.finished_at > self.cfg.result_ttl:
                with self._lock:
                    job.release_pending = True
                    job.result_ready = False
                    job.source = None
                released += self._retry_release(job)
        return released

    def release_all(self) -> None:
        """Release every known job (shutdown)."""
        with self._lock:
            ids = list(self._jobs)
        for job_id in ids:
            self.release(job_id)

    def health(self) -> HealthInfo:
        try:
            reply = self._request("GET", "/service/meta", idempotent=True,
                                  timeout=min(self.cfg.request_timeout, 10.0))
        except AdapterError as exc:
            return HealthInfo(ok=False, engine=self.name, error=exc.message)
        if reply.status_code != 200:
            return HealthInfo(ok=False, engine=self.name,
                              error=f"HTTP {reply.status_code}")
        try:
            version = self._json(reply).get("version")
        except AdapterError as exc:
            return HealthInfo(ok=False, engine=self.name, error=exc.message)
        return HealthInfo(
            ok=True, engine=self.name,
            version=str(version) if version is not None else None,
            details={"active_jobs": self.active_jobs(),
                     "formats": list(self.cfg.formats)},
        )
