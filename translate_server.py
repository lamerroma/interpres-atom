import io
import re
import csv
import json
import os
import sqlite3
import logging
import datetime
import uuid
import threading
import functools
import inspect
import secrets
import base64
import time
import subprocess
from contextlib import closing, contextmanager
from typing import Annotated, Literal
from urllib.parse import quote

# ── Dependency check ─────────────────────────────────────────────────────────
_REQUIRED = {
    "requests":   "requests",
    "fastapi":    "fastapi",
    "pydantic":   "pydantic",
    "docx":       "python-docx",
    "fitz":       "pymupdf",
    "pypdf":      "pypdf",
    "mammoth":    "mammoth",
    "html2text":  "html2text",
}
_missing = []
for _mod, _pkg in _REQUIRED.items():
    try:
        __import__(_mod)
    except ImportError:
        _missing.append(_pkg)
if _missing:
    raise SystemExit(
        f"\n[Interpres-Atom] Відсутні залежності: {', '.join(_missing)}\n"
        f"Встановіть: pip install {' '.join(_missing)}\n"
    )

_OPTIONAL = {"pptx": "python-pptx", "regex": "regex"}
_missing_opt = []
for _mod, _pkg in _OPTIONAL.items():
    try:
        __import__(_mod)
    except ImportError:
        _missing_opt.append(_pkg)
if _missing_opt:
    import logging as _log_startup
    _log_startup.warning(
        f"[Interpres-Atom] Опціональні залежності відсутні: {', '.join(_missing_opt)} "
        f"— переклад PPTX недоступний. Встановіть: pip install {' '.join(_missing_opt)}"
    )

import requests as req_lib
from starlette.concurrency import run_in_threadpool
from fastapi import FastAPI, UploadFile, File, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from admin_auth import (
    LoginThrottle, admin_password_configured, check_credentials, hash_password,
    same_origin,
)
from announcement import AnnouncementStore, AnnouncementUpdate
from session_store import (
    OWNER_COOKIE, ActiveJobs, Job, JobLimitError, ResultQuotaError, ResultStore,
    new_owner_token, valid_owner_token,
)
import glossary as glossary_mod
import postprocess
import request_limits
import ooxml_limits
import polyglot_checks
import polyglot_client
import polyglot_glossary
import polyglot_layout
from job_stream import JobStream
from ollama_gateway.budget import BudgetExceeded, MemoryBudget
import error_codes
from html_sanitize import PREVIEW_CSP, sanitize_html
from llm_scheduler import KIND_FILE, KIND_TEXT, LLMScheduler, SchedulerStopped
import text_adapter

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("translator")

# ── Configuration ────────────────────────────────────────────────────────────

CONFIG_FILE = os.environ.get("INTERPRES_CONFIG_FILE") or os.path.join(
    os.path.dirname(__file__), "translator_config.json")

DEFAULTS = {
    "base_url":        "http://127.0.0.1:11434/v1",
    "model":           "rinex20/translategemma3:12b",         # documents
    "polyglot_model":  "hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0",   # text, chosen first on the page
    "max_tokens":      4096,
    "llm_timeout":     180,
    "chunk_size":      3000,
    "temperature":     0.1,
    "retry":           2,
    "insert_mode":     "replace",
    "separator":       "\n",
    "custom_prompt":   "",
    "auth_user":       "admin",
    "max_pdf_pages":   10,
    "max_chars":       30000,
    "max_upload_mb":   50,
    "stats_retention_days": 30,
}

ANNOUNCEMENT_FILE = os.environ.get("INTERPRES_ANNOUNCEMENT_FILE") or os.path.join(
    os.path.dirname(CONFIG_FILE), "announcement.json")
ANNOUNCEMENT = AnnouncementStore(ANNOUNCEMENT_FILE)

HOST = os.environ.get("INTERPRES_HOST", "0.0.0.0")
PORT = int(os.environ.get("INTERPRES_PORT", "7860"))
APP_VERSION = "2.0.0-beta.1"

LANG_NAMES_UK = {
    "Arabic":     "Арабська",
    "Bulgarian":  "Болгарська",
    "Chinese":    "Китайська",
    "Czech":      "Чеська",
    "Danish":     "Данська",
    "Dutch":      "Нідерландська",
    "English":    "Англійська",
    "Esperanto":  "Есперанто",
    "Finnish":    "Фінська",
    "French":     "Французька",
    "German":     "Німецька",
    "Greek":      "Грецька",
    "Gujarati":   "Гуджараті",
    "Hebrew":     "Іврит",
    "Hindi":      "Гінді",
    "Hungarian":  "Угорська",
    "Indonesian": "Індонезійська",
    "Italian":    "Італійська",
    "Japanese":   "Японська",
    "Korean":     "Корейська",
    "Latin":      "Латинська",
    "Persian":    "Перська",
    "Polish":     "Польська",
    "Portuguese": "Португальська",
    "Romanian":   "Румунська",
    "Russian":    "російська",
    "Slovak":     "Словацька",
    "Spanish":    "Іспанська",
    "Swedish":    "Шведська",
    "Tagalog":    "Тагальська",
    "Thai":       "Тайська",
    "Turkish":    "Турецька",
    "Ukrainian":  "Українська",
    "Vietnamese": "В'єтнамська",
}

LANG_MAP = {
    "Arabic":     "ar",
    "Bulgarian":  "bg",
    "Chinese":    "zh",
    "Czech":      "cs",
    "Danish":     "da",
    "Dutch":      "nl",
    "English":    "en",
    "Esperanto":  "eo",
    "Finnish":    "fi",
    "French":     "fr",
    "German":     "de",
    "Greek":      "el",
    "Gujarati":   "gu",
    "Hebrew":     "he",
    "Hindi":      "hi",
    "Hungarian":  "hu",
    "Indonesian": "id",
    "Italian":    "it",
    "Japanese":   "ja",
    "Korean":     "ko",
    "Latin":      "la",
    "Persian":    "fa",
    "Polish":     "pl",
    "Portuguese": "pt",
    "Romanian":   "ro",
    "Russian":    "ru",
    "Slovak":     "sk",
    "Spanish":    "es",
    "Swedish":    "sv",
    "Tagalog":    "tl",
    "Thai":       "th",
    "Turkish":    "tr",
    "Ukrainian":  "uk",
    "Vietnamese": "vi",
}



def load_config() -> dict:
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return {**DEFAULTS, **data}
        except Exception:
            pass
    return dict(DEFAULTS)


def save_config(cfg: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass


CFG = load_config()

# ── Glossary ─────────────────────────────────────────────────────────────────
GLOSSARY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "glossaries")
GLOSSARY_CUSTOM = os.path.join(os.path.dirname(os.path.abspath(CONFIG_FILE)),
                               "glossary_custom.csv")
GLOSSARY_ENABLED = os.environ.get("INTERPRES_GLOSSARY", "1") != "0"
GLOSSARY = glossary_mod.Glossary()


def _custom_glossary_entries() -> list:
    try:
        with open(GLOSSARY_CUSTOM, "rb") as fh:
            return glossary_mod.parse_csv(fh.read())
    except FileNotFoundError:
        return []


def reload_glossary() -> None:
    """Custom entries come first, so they override built-in ones."""
    GLOSSARY.replace(_custom_glossary_entries() + glossary_mod.load_dir(GLOSSARY_DIR))


try:
    reload_glossary()
except Exception as _e:  # a broken file must not stop the service
    logging.getLogger(__name__).error(f"Glossary load failed: {_e}")


def _glossary_hint(text: str, lang_from: str, lang_to: str) -> str:
    if not GLOSSARY_ENABLED:
        return ""
    return glossary_mod.prompt_hint(GLOSSARY.find(text, lang_from, lang_to), lang_to)


class TranslationError(RuntimeError):
    """Raised when the translation backend cannot produce a valid result.

    The message is built only from fixed text and numbers (never from
    document content or third-party exception text); ``code`` is one of
    ``error_codes.MESSAGES``.
    """

    def __init__(self, message: str, code: str = "translation_failed"):
        super().__init__(message)
        self.code = error_codes.safe_code(code)


def _retry_count() -> int:
    try:
        return max(1, int(CFG.get("retry", 2)))
    except (TypeError, ValueError):
        return 2

# ── Stats DB ─────────────────────────────────────────────────────────────────

STATS_DB = os.environ.get("INTERPRES_STATS_DB") or os.path.join(
    os.path.dirname(__file__), "stats.db")
_stats_lock = threading.Lock()


@contextmanager
def _stats_conn():
    conn = sqlite3.connect(STATS_DB)
    conn.row_factory = sqlite3.Row
    # Overwrite deleted rows instead of leaving them in free pages.
    conn.execute("PRAGMA secure_delete = ON")
    try:
        yield conn
    finally:
        conn.close()


_STATS_KEEP = 200  # max detailed records to keep


def init_stats_db():
    # INTERPRES_STATS_DB may point to a separate writable directory (Docker
    # volume, /var/lib/...), so the application code can stay read-only.
    # SQLite also writes its journal next to the database file.
    db_dir = os.path.dirname(os.path.abspath(STATS_DB))
    try:
        os.makedirs(db_dir, exist_ok=True)
    except OSError as e:
        raise RuntimeError(f"Cannot create the statistics directory {db_dir} "
                           f"(INTERPRES_STATS_DB): {type(e).__name__}") from None
    if not os.access(db_dir, os.W_OK):
        raise RuntimeError(f"The statistics directory {db_dir} is not writable; "
                           "set INTERPRES_STATS_DB to a writable path")
    with _stats_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                ip TEXT,
                kind TEXT NOT NULL,
                filename TEXT,
                file_ext TEXT,
                lang_from TEXT,
                lang_to TEXT,
                chars INTEGER,
                pages INTEGER,
                duration REAL,
                status TEXT NOT NULL,
                error TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stats_totals (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                total INTEGER DEFAULT 0,
                success INTEGER DEFAULT 0,
                errors INTEGER DEFAULT 0,
                stopped INTEGER DEFAULT 0,
                total_chars INTEGER DEFAULT 0,
                total_seconds REAL DEFAULT 0,
                total_pages INTEGER DEFAULT 0
            )
        """)
        conn.execute("INSERT OR IGNORE INTO stats_totals (id) VALUES (1)")
        # File names are document data and must not be kept; scrub rows
        # written by older versions (the column stays for compatibility).
        scrubbed = conn.execute(
            "UPDATE stats SET filename = NULL WHERE filename IS NOT NULL"
        ).rowcount
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gpu_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                gpu_index INTEGER NOT NULL,
                name TEXT NOT NULL,
                utilization_percent REAL,
                memory_used_mib REAL,
                memory_total_mib REAL,
                temperature_c REAL,
                power_w REAL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_gpu_metrics_timestamp
            ON gpu_metrics(timestamp)
        """)
        conn.commit()
    if scrubbed:
        with _stats_conn() as conn:
            conn.execute("VACUUM")
        log.info(f"Removed file names from {scrubbed} stats record(s)")


def _rotate_stats(conn):
    """Move oldest records beyond _STATS_KEEP into totals, then delete them."""
    count = conn.execute("SELECT COUNT(*) FROM stats").fetchone()[0]
    overflow = count - _STATS_KEEP
    if overflow <= 0:
        return
    rows = conn.execute("""
        SELECT status, chars, duration, pages FROM stats
        ORDER BY id ASC LIMIT ?
    """, (overflow,)).fetchall()
    totals = {"total": 0, "success": 0, "errors": 0, "stopped": 0,
              "total_chars": 0, "total_seconds": 0.0, "total_pages": 0}
    for r in rows:
        totals["total"] += 1
        if r["status"] == "success":  totals["success"] += 1
        elif r["status"] == "error":  totals["errors"] += 1
        elif r["status"] == "stopped": totals["stopped"] += 1
        totals["total_chars"]   += r["chars"] or 0
        totals["total_seconds"] += r["duration"] or 0.0
        totals["total_pages"]   += r["pages"] or 0
    conn.execute("""
        UPDATE stats_totals SET
            total         = total         + :total,
            success       = success       + :success,
            errors        = errors        + :errors,
            stopped       = stopped       + :stopped,
            total_chars   = total_chars   + :total_chars,
            total_seconds = total_seconds + :total_seconds,
            total_pages   = total_pages   + :total_pages
        WHERE id = 1
    """, totals)
    conn.execute("""
        DELETE FROM stats WHERE id IN (
            SELECT id FROM stats ORDER BY id ASC LIMIT ?
        )
    """, (overflow,))


def _sanitize_stat_error(error, filename: str | None = None) -> str | None:
    """Reduce an error to an allowlisted code: free text is never stored."""
    if not error:
        return None
    if isinstance(error, BaseException):
        return error_codes.code_for_exception(error)
    return error_codes.safe_code(error)


def log_stat(**kwargs):
    """Record technical statistics only: never file names or document text."""
    fields = ["timestamp", "ip", "kind", "filename", "file_ext",
              "lang_from", "lang_to", "chars", "pages", "duration",
              "status", "error"]
    kwargs["error"] = _sanitize_stat_error(kwargs.get("error"), kwargs.get("filename"))
    kwargs["filename"] = None
    values = [kwargs.get(f) for f in fields]
    if not values[0]:
        values[0] = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        with _stats_lock, _stats_conn() as conn:
            conn.execute(
                f"INSERT INTO stats ({','.join(fields)}) "
                f"VALUES ({','.join(['?'] * len(fields))})",
                values,
            )
            _rotate_stats(conn)
            conn.commit()
    except Exception as e:
        log.error("log_stat failed: %s", error_codes.describe(e))


def get_recent_stats(limit=100):
    with _stats_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM stats ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_stats_summary():
    with _stats_conn() as conn:
        cur = conn.execute("""
            SELECT
              COUNT(*) AS total,
              SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success,
              SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS errors,
              SUM(CASE WHEN status='stopped' THEN 1 ELSE 0 END) AS stopped,
              SUM(chars) AS total_chars,
              SUM(duration) AS total_seconds,
              SUM(pages) AS total_pages
            FROM stats
        """).fetchone()
        tot = conn.execute("SELECT * FROM stats_totals WHERE id=1").fetchone()
    result = {
        "total":         (cur["total"] or 0)         + (tot["total"] or 0),
        "success":       (cur["success"] or 0)       + (tot["success"] or 0),
        "errors":        (cur["errors"] or 0)        + (tot["errors"] or 0),
        "stopped":       (cur["stopped"] or 0)       + (tot["stopped"] or 0),
        "total_chars":   (cur["total_chars"] or 0)   + (tot["total_chars"] or 0),
        "total_seconds": (cur["total_seconds"] or 0) + (tot["total_seconds"] or 0),
        "total_pages":   (cur["total_pages"] or 0)   + (tot["total_pages"] or 0),
    }
    return result


def purge_old_stats(days: int | None = None, now: float | None = None) -> int:
    """Delete per-request rows (they hold client IPs) older than the retention
    period. Aggregated totals in stats_totals are kept."""
    try:
        days = int(CFG.get("stats_retention_days", 30) if days is None else days)
    except (TypeError, ValueError):
        days = 30
    if days <= 0:
        return 0
    cutoff = datetime.datetime.fromtimestamp((now or time.time()) - days * 86400)
    cutoff_str = cutoff.isoformat(timespec="seconds")
    with _stats_lock, _stats_conn() as conn:
        cur = conn.execute("DELETE FROM stats WHERE timestamp < ?", (cutoff_str,))
        conn.commit()
        return cur.rowcount or 0


def clear_stats():
    with _stats_lock, _stats_conn() as conn:
        conn.execute("DELETE FROM stats")
        conn.execute("""
            UPDATE stats_totals SET
                total=0, success=0, errors=0, stopped=0,
                total_chars=0, total_seconds=0, total_pages=0
            WHERE id=1
        """)
        conn.commit()


init_stats_db()

# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI()


ADMIN_PATHS = ("/admin", "/config")
ADMIN_ENV_PASSWORD = os.environ.get("INTERPRES_ADMIN_PASSWORD") or None
# Fields that never leave the server through /config.
SECRET_CONFIG_KEYS = ("auth_pass", "auth_pass_hash")
_login_throttle = LoginThrottle()

ADMIN_NOT_CONFIGURED_HTML = """<!doctype html><html lang="uk"><meta charset="utf-8">
<title>Interpres-Atom — пароль не задано</title>
<body style="font-family:sans-serif;max-width:640px;margin:40px auto;line-height:1.5">
<h2>Пароль адміністратора не задано</h2>
<p>Адмін-панель вимкнена, доки не задано власний пароль. Стандартний пароль більше не приймається.</p>
<p>На сервері від root виконайте:</p>
<pre style="background:#f1f5f9;padding:12px">cd /opt/interpres-atom
runuser -u interpres -- .venv/bin/python translate_server.py --set-admin-password
systemctl restart interpres-atom</pre>
<p>Або задайте змінну середовища <code>INTERPRES_ADMIN_PASSWORD</code> у systemd-сервісі.</p>
</body></html>"""


def _is_admin_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in ADMIN_PATHS)


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    path = request.url.path
    if not _is_admin_path(path):
        return await call_next(request)
    if path == "/admin/logout":
        # Always 401 and no WWW-Authenticate, so the browser drops cached
        # credentials without a new prompt. Not counted as a failed login.
        return Response(status_code=401, headers={"Cache-Control": "no-store"})
    if not admin_password_configured(CFG, ADMIN_ENV_PASSWORD):
        return HTMLResponse(ADMIN_NOT_CONFIGURED_HTML, status_code=503)

    client_ip = request.client.host if request.client else "unknown"
    wait = _login_throttle.retry_after(client_ip)
    if wait:
        return Response(status_code=429, headers={"Retry-After": str(wait)})

    auth = request.headers.get("Authorization", "")
    authorized = False
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8")
            user, _, pwd = decoded.partition(":")
            authorized = check_credentials(user, pwd, CFG, ADMIN_ENV_PASSWORD)
        except Exception:
            authorized = False
        if not authorized:
            _login_throttle.failure(client_ip)
            log.warning("Admin login failed from %s", client_ip)
    if not authorized:
        return Response(
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Translator Admin", charset="UTF-8"'},
        )
    _login_throttle.success(client_ip)

    if request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin(
        request.headers, request.headers.get("host")
    ):
        log.warning("Blocked cross-site admin request to %s from %s", path, client_ip)
        return JSONResponse({"error": "cross-site request blocked"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def client_owner_cookie(request: Request, call_next):
    """Give every client an opaque owner token used to bind jobs and results."""
    token = request.cookies.get(OWNER_COOKIE)
    issued = not valid_owner_token(token)
    if issued:
        token = new_owner_token()
    request.state.owner = token
    response = await call_next(request)
    if issued:
        response.set_cookie(
            OWNER_COOKIE, token,
            httponly=True, samesite="strict", path="/",
            secure=request.url.scheme == "https",
        )
    return response


def _owner(request: Request) -> str | None:
    return getattr(request.state, "owner", None)


# Results are kept only in RAM, bound to the owner, and dropped on release
# by the client, after RESULT_TTL seconds, or on restart.
RESULT_TTL = max(60, int(os.environ.get("INTERPRES_RESULT_TTL", "900")))
def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except ValueError:
        return default


# Limits on running/queued jobs (0 = unlimited) and concurrent LLM requests.
_active = ActiveJobs(
    max_per_owner=_env_int("INTERPRES_MAX_JOBS_PER_USER", 3),
    max_total=_env_int("INTERPRES_MAX_JOBS", 50),
)
# ── Ollama Gateway for the text adapter (Issue #8, docs/v2/adapters/TEXT.md) ─
# With INTERPRES_GATEWAY_URL set, text translations call Ollama only through
# the gateway (Bearer token, owner = HMAC of the session, job = request id)
# and wait in its shared queue; the local LLMScheduler is not used for them,
# so no slot is held while waiting at the gateway.  Documents keep using
# ``base_url`` and the local scheduler until their modules move over.
# (Superseded for the v1 engines too: see _llm_post below.)
# The token comes from INTERPRES_GATEWAY_TOKEN or INTERPRES_GATEWAY_TOKEN_FILE
# (Docker secret) only: never from translator_config.json, never logged.
# Without a valid token the text adapter refuses to run instead of falling
# back to Ollama directly.
def _gateway_secret() -> str:
    token = os.environ.get("INTERPRES_GATEWAY_TOKEN", "")
    path = os.environ.get("INTERPRES_GATEWAY_TOKEN_FILE", "")
    if not token and path:
        try:
            with open(path, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            log.error("Cannot read INTERPRES_GATEWAY_TOKEN_FILE")
    return token


def _load_gateway() -> tuple["text_adapter.GatewayLink | None", bool]:
    """(link, configured): configured without a link = misconfiguration."""
    url = os.environ.get("INTERPRES_GATEWAY_URL", "").strip()
    if not url:
        return None, False
    try:
        link = text_adapter.GatewayLink(
            url, _gateway_secret(),
            queue_timeout=float(os.environ.get("INTERPRES_GATEWAY_QUEUE_TIMEOUT", "900")))
    except ValueError as e:
        # the message names the setting, never the token
        log.error(f"Ollama Gateway disabled for text translation: {e}")
        return None, True
    log.info(f"Text translation uses the Ollama Gateway at {link.base_url}")
    return link, True


_GATEWAY, _GATEWAY_CONFIGURED = _load_gateway()


# All requests to the LLM server, from every user and job, go through one
# queue.  Without the gateway that is this local scheduler (one slot = one
# request on the GPU at a time).  With INTERPRES_GATEWAY_URL the gateway's
# queue is the only one: every engine, also the v1 ones, sends its model
# calls there (_llm_post), and the local scheduler grants at once so that no
# job holds a local slot or ticket while it waits at the gateway.
_LOCAL_LLM_QUEUE = not _GATEWAY_CONFIGURED
_llm = LLMScheduler(slots=_env_int("INTERPRES_LLM_SLOTS", 1, minimum=1)
                    if _LOCAL_LLM_QUEUE else 1_000_000)

_GATEWAY_HTTP = req_lib.Session()
_GATEWAY_HTTP.trust_env = False      # the token never goes through an env proxy


def _check_gateway() -> None:
    """Raise unless the configured address is our gateway (fail closed)."""
    if _GATEWAY is None:
        raise req_lib.exceptions.ConnectionError("gateway not configured")
    if not _GATEWAY.verified():
        raise req_lib.exceptions.ConnectionError("gateway identity not confirmed")


def _llm_post(path: str, job, *, payload: dict, stream: bool = False,
              openai: bool = False):
    """POST to the model server for a v1 engine.

    ``path`` is the native Ollama path (``/api/chat``) or, with ``openai``,
    the OpenAI-compatible one (``/chat/completions`` under ``/v1``).  With the
    gateway the call carries ``<token>:<owner>:<job>:<kind>`` of ``job`` (the
    request's stop event) and waits in the gateway queue; a misconfigured
    gateway fails closed instead of calling Ollama directly."""
    if _GATEWAY_CONFIGURED:
        _check_gateway()
        url = _GATEWAY.base_url + ("/v1" + path if openai else path)
        headers = _GATEWAY.credentials(
            getattr(job, "owner", None), getattr(job, "request_id", None) or "v1",
            getattr(job, "kind", KIND_TEXT))
        headers["Content-Type"] = "application/json"
        timeout = (10, float(CFG["llm_timeout"]) + _GATEWAY.queue_timeout)
        return _GATEWAY_HTTP.post(url, json=payload, headers=headers, timeout=timeout,
                                  stream=stream, allow_redirects=False)
    if openai:
        return req_lib.post(f"{CFG['base_url']}{path}",
                            headers={"Authorization": "Bearer dummy",
                                     "Content-Type": "application/json"},
                            json=payload, timeout=CFG["llm_timeout"], stream=stream)
    extra = {"stream": True} if stream else {}       # same call shape as before
    return req_lib.post(f"{_ollama_native_host()}{path}", json=payload,
                        timeout=CFG["llm_timeout"], **extra)


def _llm_get_tags(timeout: float, path: str = "/api/tags"):
    """GET an info endpoint of the model server (``/api/tags``, ``/api/ps``),
    through the gateway if configured."""
    if _GATEWAY_CONFIGURED:
        _check_gateway()
        return _GATEWAY_HTTP.get(_GATEWAY.base_url + path, timeout=timeout,
                                 headers=_GATEWAY.credentials(None, "health"),
                                 allow_redirects=False)
    return req_lib.get(f"{_ollama_native_host()}{path}", timeout=timeout)


def _llm_bound(on_stop):
    """Run an LLM-calling function only while holding a scheduler slot.

    The job is the function's ``stop_event`` argument.  ``on_stop`` gives the
    value to return if the job is stopped while waiting for its turn.
    Generator functions keep the slot until they finish.
    """
    def decorate(fn):
        sig = inspect.signature(fn)

        def job_of(args, kwargs):
            return sig.bind_partial(*args, **kwargs).arguments.get("stop_event")

        if inspect.isgeneratorfunction(fn):
            @functools.wraps(fn)
            def gen_wrapper(*args, **kwargs):
                try:
                    with _llm.slot(job_of(args, kwargs)):
                        yield from fn(*args, **kwargs)
                except SchedulerStopped:
                    return
            return gen_wrapper

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                with _llm.slot(job_of(args, kwargs)):
                    return fn(*args, **kwargs)
            except SchedulerStopped:
                return on_stop(*args, **kwargs)
        return wrapper
    return decorate


def _start_job(request: Request, kind: str):
    """Register a job, or build an SSE 429 response if limits are reached."""
    try:
        request_id, job = _active.start(_owner(request), kind)
    except JobLimitError as e:
        message = str(e)

        def reject():
            yield f"data: {json.dumps({'type': 'error', 'text': message})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        return None, None, StreamingResponse(
            reject(), media_type="text/event-stream", status_code=429)
    return request_id, job, None
_MIB = 1024 * 1024
# RAM quotas for finished results (file + preview), see session_store.
RESULT_MAX_MB = _env_int("INTERPRES_RESULT_MAX_MB", 1024, 1)
RESULT_MAX_MB_PER_USER = _env_int("INTERPRES_RESULT_MAX_MB_PER_USER", 200, 1)
RESULT_MAX_PER_USER = _env_int("INTERPRES_RESULT_MAX_PER_USER", 10, 1)
# One quota for all document uploads that are being received or translated
# (request_limits); a stalled upload is dropped after INTERPRES_UPLOAD_TIMEOUT.
INPUT_MAX_MB = _env_int("INTERPRES_INPUT_MAX_MB", 256, 1)
UPLOAD_TIMEOUT = _env_int("INTERPRES_UPLOAD_TIMEOUT", 300, 1)
_FORM_OVERHEAD = 256 * 1024                    # multipart headers and form fields
_input_budget = MemoryBudget(INPUT_MAX_MB * _MIB + _FORM_OVERHEAD, max_requests=200)
# An Office file grows many times when it is unpacked and parsed: a 10 KB file
# can need hundreds of MB.  That memory is reserved separately, by an estimate
# made before any engine opens the file (ooxml_limits).
PARSE_MAX_MB = _env_int("INTERPRES_PARSE_MAX_MB", 768, 16)
_MAX_UNPACKED = 512 * _MIB                     # sum of the parts of one file
_parse_budget = MemoryBudget(PARSE_MAX_MB * _MIB, max_requests=200)
_UPLOAD_PATHS = frozenset({"/translate-file", "/admin/glossary"})


def _max_upload_mb() -> int:
    """The admin's file limit, never above the quota for all uploads."""
    return min(int(CFG.get("max_upload_mb", 50)), INPUT_MAX_MB)


_results = ResultStore(ttl_seconds=RESULT_TTL,
                       max_total_bytes=RESULT_MAX_MB * _MIB,
                       max_owner_bytes=RESULT_MAX_MB_PER_USER * _MIB,
                       max_owner_items=RESULT_MAX_PER_USER)


_STATS_PURGE_EVERY = 3600


def _result_janitor() -> None:
    next_stats_purge = 0.0
    while True:
        try:
            removed = _results.purge_expired()
            if removed:
                log.info(f"Expired {removed} translation result(s) from memory")
            if time.monotonic() >= next_stats_purge:
                next_stats_purge = time.monotonic() + _STATS_PURGE_EVERY
                purged = purge_old_stats()
                if purged:
                    log.info(f"Removed {purged} statistics row(s) past retention")
        except Exception as e:  # never let the janitor die
            log.warning(f"Result janitor error: {e}")
        time.sleep(30)


threading.Thread(target=_result_janitor, daemon=True).start()
_sessions: dict[str, tuple[float, str]] = {}  # session_id -> (last_seen, client_ip)
_SESSION_TTL = 45                       # seconds before a session is considered gone
_sessions_lock = threading.Lock()



def _online_sessions_snapshot(now: float | None = None) -> tuple[int, list[dict]]:
    now = now or time.time()
    with _sessions_lock:
        stale = [sid for sid, (last_seen, _) in _sessions.items()
                 if now - last_seen > _SESSION_TTL]
        for sid in stale:
            _sessions.pop(sid, None)

        by_ip: dict[str, dict] = {}
        for last_seen, client_ip in _sessions.values():
            client = by_ip.setdefault(client_ip, {
                "ip": client_ip,
                "sessions": 0,
                "last_seen_seconds": _SESSION_TTL + 1,
            })
            client["sessions"] += 1
            client["last_seen_seconds"] = min(
                client["last_seen_seconds"],
                max(0, round(now - last_seen)),
            )
        clients = sorted(by_ip.values(), key=lambda item: item["ip"])
        return len(_sessions), clients


def _online_session_count(now: float | None = None) -> int:
    return _online_sessions_snapshot(now)[0]


def _local_gpu_status() -> dict:
    query = (
        "index,name,utilization.gpu,memory.used,memory.total,"
        "temperature.gpu,power.draw"
    )
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                f"--query-gpu={query}",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        )
        gpus = []
        for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
            if len(row) != 7:
                continue
            index, name, utilization, memory_used, memory_total, temp, power = row
            def number(value: str) -> float | None:
                try:
                    return float(value)
                except ValueError:
                    return None

            gpus.append({
                "index": int(index),
                "name": name,
                "utilization_percent": number(utilization),
                "memory_used_mib": number(memory_used),
                "memory_total_mib": number(memory_total),
                "temperature_c": number(temp),
                "power_w": number(power),
            })
        if not gpus:
            return {"available": False, "gpus": [], "error": "No GPU data"}
        return {"available": True, "gpus": gpus, "error": None}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"available": False, "gpus": [], "error": str(exc)}


def _ollama_gpu_status() -> dict:
    """GPU view from a remote Ollama server: VRAM held by loaded models.

    Ollama does not report utilisation, temperature or power, so those stay
    None. Used when nvidia-smi is not available on this host.
    """
    try:
        resp = _llm_get_tags(timeout=3, path="/api/ps")
        resp.raise_for_status()
        loaded = resp.json().get("models", []) or []
    except Exception as exc:
        return {"available": False, "gpus": [], "error": f"Ollama /api/ps: {exc}",
                "source": "ollama"}
    models = []
    vram_bytes = 0
    for m in loaded:
        size_vram = int(m.get("size_vram") or 0)
        vram_bytes += size_vram
        models.append({
            "name": m.get("name") or m.get("model") or "?",
            "vram_mib": round(size_vram / 1048576),
            "expires_at": m.get("expires_at"),
        })
    total = CFG.get("gpu_vram_total_mib")
    return {
        "available": True,
        "source": "ollama",
        "error": None,
        "models": models,
        "gpus": [{
            "index": 0,
            "name": "Ollama (віддалений сервер)",
            "utilization_percent": None,
            "memory_used_mib": round(vram_bytes / 1048576),
            "memory_total_mib": float(total) if total else None,
            "temperature_c": None,
            "power_w": None,
        }],
    }


def _gpu_status() -> dict:
    status = _local_gpu_status()
    if status.get("available"):
        status["source"] = "nvidia-smi"
        return status
    remote = _ollama_gpu_status()
    if remote.get("available"):
        return remote
    remote["error"] = f"{status.get('error')}; {remote.get('error')}"
    return remote


def _store_gpu_metrics(status: dict, timestamp: float | None = None) -> None:
    if not status.get("available") or not status.get("gpus"):
        return
    timestamp = timestamp or time.time()
    fields = (
        "timestamp", "gpu_index", "name", "utilization_percent",
        "memory_used_mib", "memory_total_mib", "temperature_c", "power_w",
    )
    try:
        with _stats_lock, _stats_conn() as conn:
            conn.executemany(
                f"INSERT INTO gpu_metrics ({','.join(fields)}) "
                f"VALUES ({','.join(['?'] * len(fields))})",
                [
                    (
                        timestamp, gpu["index"], gpu["name"],
                        gpu["utilization_percent"], gpu["memory_used_mib"],
                        gpu["memory_total_mib"], gpu["temperature_c"],
                        gpu["power_w"],
                    )
                    for gpu in status["gpus"]
                ],
            )
            conn.execute(
                "DELETE FROM gpu_metrics WHERE timestamp < ?",
                (timestamp - 24 * 60 * 60,),
            )
            conn.commit()
    except Exception as exc:
        log.warning(f"GPU metrics storage failed: {exc}")


def get_gpu_history(hours: int = 3) -> list[dict]:
    hours = max(1, min(int(hours), 6))
    since = time.time() - hours * 60 * 60
    with _stats_conn() as conn:
        rows = conn.execute(
            """
            SELECT timestamp, gpu_index, name, utilization_percent,
                   memory_used_mib, memory_total_mib, temperature_c, power_w
            FROM gpu_metrics
            WHERE timestamp >= ?
            ORDER BY timestamp ASC, gpu_index ASC
            """,
            (since,),
        ).fetchall()
    return [dict(row) for row in rows]


def _gpu_monitor_worker() -> None:
    while True:
        _store_gpu_metrics(_gpu_status())
        time.sleep(30)


_gpu_monitor_started = False
_gpu_monitor_start_lock = threading.Lock()


@app.on_event("startup")
def _start_gpu_monitor() -> None:
    global _gpu_monitor_started
    with _gpu_monitor_start_lock:
        if _gpu_monitor_started:
            return
        threading.Thread(target=_gpu_monitor_worker, daemon=True).start()
        _gpu_monitor_started = True


def extract_text(filename: str, content: bytes) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "txt"
    if ext == "pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(content))
        pages = []
        for page in reader.pages:
            text = page.extract_text() or ""
            if text.strip():
                pages.append(text)
        return "\n\n".join(pages)
    elif ext == "docx":
        from docx import Document
        doc = Document(io.BytesIO(content))
        return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())
    else:
        return content.decode("utf-8", errors="replace")


def split_chunks(text: str) -> list[str]:
    max_chars = CFG["chunk_size"]
    paragraphs = text.split("\n\n")
    chunks, current, current_len = [], [], 0
    for para in paragraphs:
        if current and current_len + len(para) > max_chars:
            chunks.append("\n\n".join(current))
            current, current_len = [para], len(para)
        else:
            current.append(para)
            current_len += len(para)
    if current:
        chunks.append("\n\n".join(current))
    return [c for c in chunks if c.strip()]


@_llm_bound(on_stop=lambda *a, **k: None)
def call_llm(messages: list, stop_event: threading.Event) -> str | None:
    resp = _llm_post(
        "/chat/completions", stop_event, openai=True, stream=True,
        payload={"model": CFG["model"], "stream": True, "max_tokens": CFG["max_tokens"],
                 "messages": messages},
    )
    collected = []
    for raw_line in resp.iter_lines():
        if stop_event.is_set():
            resp.close()
            return None
        if not raw_line:
            continue
        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
        if not line.startswith("data: "):
            continue
        payload = line[6:]
        if payload.strip() == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError:
            continue
        token = chunk.get("choices", [{}])[0].get("delta", {}).get("content", "")
        if token:
            collected.append(token)
    raw = "".join(collected).strip()
    result = raw.split("§")[0].strip()
    return result.replace("⟨P⟩", "\n\n").replace("⟨N⟩", "\n")


def _ollama_native_host() -> str:
    """Strip the /v1 suffix used by OpenAI-compatible endpoint."""
    url = CFG["base_url"].rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    return url


def _ollama_options() -> dict:
    """Request overrides; remaining generation settings come from Modelfile."""
    return {
        "temperature": float(CFG.get("temperature", 0.1)),
        "num_predict": int(CFG.get("max_tokens", 4096)),
    }


@_llm_bound(on_stop=lambda *a, **k: None)
def _translate_unit(text: str, lang_from: str, lang_to: str,
                    stop_event: threading.Event) -> str | None:
    """Translate a single short piece of text (one run / one block).

    Uses native Ollama /api/generate with a minimal prompt — much faster than
    the OpenAI-compatible /v1/chat/completions path with the heavy template,
    because for short units the template was costing more tokens than the text.
    """
    if not text or len(text.strip()) < 2:
        return text
    if stop_event.is_set():
        return None
    # Use /api/chat so Ollama applies the model's baked-in chat template
    # (Open WebUI does the same; /api/generate skips the template and the
    # model was trained to expect it).
    target = lang_to if lang_to else "Ukrainian"
    # Natural-language instruction matches what works for users in Open WebUI;
    # the model card's "To <Lang>:" anchor turned out to give worse term
    # choices than a plain "Translate to <Lang>" prompt.
    content = (_glossary_hint(text, lang_from, target)
               + f"Translate to {target}:\n\n{text}")
    last_error = "невідома помилка"
    last_code = "translation_failed"
    attempts = _retry_count()
    for attempt in range(attempts):
        if stop_event.is_set():
            return None
        try:
            resp = _llm_post(
                "/api/chat", stop_event, stream=False,
                payload={
                    "model": CFG["model"],
                    "messages": [{"role": "user", "content": content}],
                    "stream": False,
                    "options": _ollama_options(),
                },
            )
            if stop_event.is_set():
                return None
            if resp.status_code != 200:
                last_error = f"Ollama повернула HTTP {resp.status_code}"
                last_code = "llm_http_error"
                log.warning(f"{last_error} (attempt {attempt + 1}/{attempts})")
                continue
            data = resp.json()
            translated = (data.get("message", {}).get("content") or "").strip()
            if not translated:
                last_error = "Ollama повернула порожню відповідь"
                last_code = "llm_empty"
                log.warning(f"{last_error} (attempt {attempt + 1}/{attempts})")
                continue
            return postprocess.postprocess(text, translated, target)
        except req_lib.exceptions.Timeout:
            last_error = f"тайм-аут Ollama після {CFG['llm_timeout']} с"
            last_code = "llm_timeout"
            log.warning(f"{last_error} (attempt {attempt + 1}/{attempts})")
        except Exception as e:
            last_error = "помилка з'єднання з Ollama"
            last_code = error_codes.code_for_exception(e)
            if last_code == "internal_error":
                last_code = "llm_unreachable"
            log.warning(f"_translate_unit {last_error}: {error_codes.describe(e)} "
                        f"(attempt {attempt + 1}/{attempts})")

    raise TranslationError(f"Переклад не виконано: {last_error}", last_code)


def _parse_html_to_parts(html: str):
    """Parse HTML into (parts, text_indices, batch_text) for translation."""
    from html.parser import HTMLParser

    parts = []

    class _Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            parts.append(('tag', self.get_starttag_text()))
        def handle_endtag(self, tag):
            parts.append(('tag', f'</{tag}>'))
        def handle_data(self, data):
            if data.strip():
                parts.append(('text', data))
            else:
                parts.append(('tag', data))
        def handle_entityref(self, name):
            parts.append(('tag', f'&{name};'))
        def handle_charref(self, name):
            parts.append(('tag', f'&#{name};'))

    _Parser().feed(html)
    text_indices = [i for i, (t, _) in enumerate(parts) if t == 'text']
    batch = ''.join(f'⟦{i}⟧{parts[i][1]}' for i in text_indices)
    return parts, text_indices, batch


def _reconstruct_html(parts: list, text_indices: list, translated_batch: str) -> str:
    """Put translated text nodes back into HTML structure using ⟦N⟧ markers."""
    for idx in text_indices:
        marker = f'⟦{idx}⟧'
        start = translated_batch.find(marker)
        if start == -1:
            continue
        start += len(marker)
        next_marker = translated_batch.find('⟦', start)
        end = next_marker if next_marker != -1 else len(translated_batch)
        parts[idx] = ('text', translated_batch[start:end])
    return ''.join(content for _, content in parts)


def _translate_html_nodes(html: str, lang_from: str, lang_to: str,
                          stop_event: threading.Event) -> str:
    """Translate HTML preserving all tags. Text nodes only, single Ollama call."""
    parts, text_indices, batch = _parse_html_to_parts(html)
    if not text_indices:
        return html
    translated = _translate_unit(batch, lang_from, lang_to, stop_event)
    if not translated:
        return html
    return _reconstruct_html(parts, text_indices, translated)


@_llm_bound(on_stop=None)
def _translate_unit_streaming(text: str, lang_from: str, lang_to: str,
                              stop_event: threading.Event):
    """Generator that yields tokens from Ollama stream one by one."""
    if not text or len(text.strip()) < 2:
        yield text
        return
    if stop_event.is_set():
        return

    target = lang_to if lang_to else "Ukrainian"
    content = (_glossary_hint(text, lang_from, target)
               + f"Translate to {target}:\n\n{text}")

    last_error = "невідома помилка"
    last_code = "translation_failed"
    attempts = _retry_count()
    for attempt in range(attempts):
        emitted = False
        done_received = False
        try:
            resp = _llm_post(
                "/api/chat", stop_event, stream=True,
                payload={
                    "model": CFG["model"],
                    "messages": [{"role": "user", "content": content}],
                    "stream": True,
                    "options": _ollama_options(),
                },
            )
            if resp.status_code != 200:
                last_error = f"Ollama повернула HTTP {resp.status_code}"
                last_code = "llm_http_error"
                log.warning(f"{last_error} (attempt {attempt + 1}/{attempts})")
                continue

            for raw_line in resp.iter_lines():
                if stop_event.is_set():
                    resp.close()
                    return
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if data.get("done") is True:
                    done_received = True
                token = data.get("message", {}).get("content", "")
                if token:
                    emitted = True
                    yield token
            if emitted and done_received:
                return
            if emitted:
                raise TranslationError("Потік перекладу обірвався до завершення",
                                       "llm_interrupted")
            last_error = "Ollama повернула порожню потокову відповідь"
            last_code = "llm_empty"
        except req_lib.exceptions.Timeout:
            last_error = f"тайм-аут Ollama після {CFG['llm_timeout']} с"
            last_code = "llm_timeout"
            if emitted:
                raise TranslationError(f"Потік перекладу перервано: {last_error}",
                                       "llm_interrupted")
        except TranslationError:
            raise
        except Exception as e:
            last_error = "помилка з'єднання з Ollama"
            last_code = "llm_unreachable"
            log.warning(f"_translate_unit_streaming: {error_codes.describe(e)}")
            if emitted:
                raise TranslationError(f"Потік перекладу перервано: {last_error}",
                                       "llm_interrupted")
        log.warning(f"_translate_unit_streaming {last_error} (attempt {attempt + 1}/{attempts})")

    raise TranslationError(f"Переклад не виконано: {last_error}", last_code)


# ── DOCX translation — see docx_translate.py ─────────────────────────────────


@_llm_bound(on_stop=lambda batch, *a, **k: batch)
def _translate_json_segments(batch: dict, lang_to: str,
                              stop_event: threading.Event,
                              token_stats: dict | None = None,
                              keep_markdown: bool = False) -> dict:
    """Translate a batch of text segments via JSON.

    Sends {"1": "text1", "2": "text2", ...} to the LLM, expects back a JSON
    object with the same keys and translated values.  On any failure, returns
    the original texts so the document still saves cleanly.
    If token_stats dict is provided, accumulates prompt_eval_count / eval_count.
    Retries up to CFG["retry"] times on failure.
    """
    if stop_event.is_set():
        return batch

    json_input = json.dumps(batch, ensure_ascii=False)
    custom_prompt = CFG.get("custom_prompt", "").strip()
    base_instruction = (
        f"Translate each JSON value into {lang_to}. "
        "Return ONLY a valid JSON object with exactly the same keys and translated values. "
        "Do not add commentary."
    )
    if keep_markdown:
        base_instruction += (
            " Values are Markdown: keep all Markdown markup (**bold**, *italic*, "
            "list markers, headings, links) around the corresponding translated words."
        )
    if custom_prompt:
        instruction = f"{custom_prompt}\n{base_instruction}"
    else:
        instruction = base_instruction
    hint = _glossary_hint("\n".join(str(v) for v in batch.values()), "auto", lang_to)
    prompt = f"{hint}{instruction}\n\n{json_input}"

    max_retries = _retry_count()
    for attempt in range(max_retries):
        if stop_event.is_set():
            return batch
        try:
            resp = _llm_post(
                "/api/chat", stop_event, stream=False,
                payload={
                    "model": CFG["model"],
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                    "options": _ollama_options(),
                },
            )
            if stop_event.is_set():
                return batch
            if resp.status_code != 200:
                log.warning(f"_translate_json_segments HTTP {resp.status_code} (attempt {attempt+1})")
                continue

            data = resp.json()

            if token_stats is not None:
                token_stats["tok_in"]  = token_stats.get("tok_in",  0) + data.get("prompt_eval_count", 0)
                token_stats["tok_out"] = token_stats.get("tok_out", 0) + data.get("eval_count", 0)

            content = (data.get("message", {}).get("content") or "").strip()

            # Strip markdown code fences if present
            for fence in ("```json", "```"):
                if content.startswith(fence):
                    content = content[len(fence):]
                    break
            if content.endswith("```"):
                content = content[:-3]
            content = content.strip()

            parsed = json.loads(content)

            # Accept either {"1": "text"} or [{"id": "1", "t": "text"}]
            if isinstance(parsed, list):
                result = {str(item["id"]): item.get("t", "") for item in parsed
                          if isinstance(item, dict) and "id" in item}
            elif isinstance(parsed, dict):
                result = {str(k): v for k, v in parsed.items()}
            else:
                log.warning(f"_translate_json_segments unexpected type {type(parsed)} (attempt {attempt+1})")
                continue

            missing = [k for k in batch
                       if k not in result or not isinstance(result[k], str) or not result[k].strip()]
            if missing:
                log.warning(
                    f"_translate_json_segments {len(missing)} missing/empty keys "
                    f"(attempt {attempt + 1})"
                )
                continue
            return {k: (postprocess.postprocess(batch[k], v, lang_to, markdown=keep_markdown)
                        if k in batch else v)
                    for k, v in result.items()}

        except Exception as e:
            log.warning(f"_translate_json_segments attempt {attempt+1} failed: "
                        f"{error_codes.describe(e)}")

    raise TranslationError(
        f"Переклад документа не виконано: модель не повернула коректний JSON "
        f"після {max_retries} спроб",
        "llm_invalid_json",
    )


_PARA_SPLIT = re.compile(r"(\n[ \t]*\n\s*)")


def _translate_plain_text(text: str, lang_from: str, lang_to: str,
                          stop_event: threading.Event,
                          markdown: bool = False) -> str | None:
    """Translate plain text keeping its paragraph structure.

    Models (notably TranslateGemma builds with a "\n\n" stop sequence) merge
    paragraphs when given the whole text, so paragraphs are sent as JSON
    segments in batches of up to ``chunk_size`` characters: context within a
    batch is kept, and blank-line separators are restored exactly.
    A single paragraph is translated directly.
    """
    parts = _PARA_SPLIT.split(text)
    paragraphs = parts[0::2]
    separators = parts[1::2]
    indices = [i for i, p in enumerate(paragraphs) if p.strip()]
    if len(indices) <= 1:
        return _translate_unit(text, lang_from, lang_to, stop_event)

    limit = int(CFG.get("chunk_size", 3000))
    batches, current, size = [], [], 0
    for i in indices:
        if current and size + len(paragraphs[i]) > limit:
            batches.append(current)
            current, size = [], 0
        current.append(i)
        size += len(paragraphs[i])
    if current:
        batches.append(current)

    out = list(paragraphs)
    for batch_ids in batches:
        if stop_event.is_set():
            return None
        batch = {str(n + 1): paragraphs[i] for n, i in enumerate(batch_ids)}
        try:
            result = _translate_json_segments(batch, lang_to, stop_event,
                                              keep_markdown=markdown)
        except TranslationError:
            log.warning("JSON batch failed for text paragraphs; translating one by one")
            result = {}
            for key, para in batch.items():
                translated = _translate_unit(para, lang_from, lang_to, stop_event)
                if translated is None:
                    return None
                result[key] = translated
        if stop_event.is_set():
            return None
        for n, i in enumerate(batch_ids):
            translated = result[str(n + 1)].strip()
            if markdown:
                # Models italicise glossary terms and turn bold into italic.
                translated = postprocess.fix_emphasis(paragraphs[i], translated)
            out[i] = translated

    pieces = []
    for n, para in enumerate(out):
        pieces.append(para)
        if n < len(separators):
            pieces.append(separators[n])
    return "".join(pieces)


def _begin_file_progress(stop_event, total, unit):
    if isinstance(stop_event, Job):
        stop_event.begin_progress(total, unit)


def _advance_file_progress(stop_event, count=1):
    if isinstance(stop_event, Job) and not stop_event.is_set():
        stop_event.advance_progress(count)


def _translation_error_text(exc: BaseException) -> str:
    """User-facing text for a failed translation step.

    TranslationError messages are built from fixed text and numbers only, so
    they may be shown; any other exception is reduced to its code's message.
    """
    if isinstance(exc, TranslationError):
        return str(exc)
    return error_codes.message(error_codes.code_for_exception(exc))


def translate_docx_bytes(content, base_name, lang_from, lang_to, stop_event):
    """Generator. Yields ('log'|'progress'|'error'|'stopped'|'done', ...)."""
    try:
        from docx_translate import translate_docx, _collect_all_segments
        import docx as _docx_lib
        import io as _io
    except ImportError as e:
        log.error("DOCX module import failed: %s", error_codes.describe(e))
        yield ("error", "missing_dependency")
        return

    # Quick pre-check: open doc to count segments for size validation
    try:
        doc_check = _docx_lib.Document(_io.BytesIO(content))
        _, originals = _collect_all_segments(doc_check)
    except Exception as e:
        log.warning("DOCX open failed: %s", error_codes.describe(e))
        yield ("error", "file_unreadable")
        return

    total_chars = sum(len(t) for t in originals)
    total_segs = len(originals)
    yield ("log", f"DOCX: {total_segs} сегментів, {total_chars} символів")

    if total_segs == 0:
        yield ("error", "no_text")
        return

    max_chars = CFG.get("max_chars", 30000)
    if total_chars > max_chars:
        yield ("error", "file_too_large",
               f"Файл занадто великий: {total_chars} символів "
               f"(максимум {max_chars})")
        return

    _begin_file_progress(stop_event, total_segs, "segments")
    yield ("meta", {"chars": total_chars, "pages": None})

    target_lang = lang_to if lang_to else "Ukrainian"
    chunk_size  = CFG.get("chunk_size",  3000)
    insert_mode = CFG.get("insert_mode", "replace")
    separator   = CFG.get("separator",   "\n")

    # Count batches for progress reporting
    n_batches = max(1, -(-total_chars // chunk_size))  # ceil division
    yield ("log", f"DOCX: ~{n_batches} запитів до моделі (режим: {insert_mode})")

    token_stats = {"tok_in": 0, "tok_out": 0}
    def translate_batch_with_progress(batch, lang, stop_ev):
        result = _translate_json_segments(batch, lang, stop_ev, token_stats=token_stats)
        _advance_file_progress(stop_ev, len(batch))
        return result

    try:
        translated_bytes = translate_docx(
            content,
            target_lang,
            translate_batch_with_progress,
            stop_event,
            chunk_size=chunk_size,
            insert_mode=insert_mode,
            separator=separator,
        )
    except Exception as e:
        if stop_event.is_set():
            yield ("stopped",)
        else:
            log.warning("DOCX translation failed: %s", error_codes.describe(e))
            yield ("error", error_codes.code_for_exception(e), _translation_error_text(e))
        return

    if stop_event.is_set():
        yield ("stopped",)
        return

    yield ("progress", "Завершено", 100)
    yield ("stats", token_stats["tok_in"], token_stats["tok_out"])
    yield ("done",
           f"{base_name}_translated.docx",
           "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
           translated_bytes)


_CYRILLIC_FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-R.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]

def _find_cyrillic_font() -> str | None:
    for path in _CYRILLIC_FONT_PATHS:
        if os.path.exists(path):
            return path
    return None


def _pdf_font_kwargs() -> dict | None:
    """Font for translated PDF text that covers Cyrillic, or None if absent.

    Prefers a system TTF; otherwise Noto Sans from the pymupdf-fonts package
    (a requirement), so a minimal server without fonts still works.
    """
    path = _find_cyrillic_font()
    if path:
        return {"fontfile": path, "fontname": "cyr"}
    try:
        import pymupdf_fonts  # noqa: F401  (registers the "notos" font)
        import fitz
        if fitz.Font("notos").has_glyph(ord("Ж")):
            return {"fontname": "notos"}
    except Exception:
        pass
    return None


def translate_pdf_bytes(content, base_name, lang_from, lang_to, stop_event):
    try:
        import fitz
    except ImportError:
        yield ("error", "missing_dependency")
        return

    try:
        doc = fitz.open(stream=content, filetype="pdf")
    except Exception as e:
        log.warning("PDF open failed: %s", error_codes.describe(e))
        yield ("error", "file_unreadable")
        return

    font_kwargs = _pdf_font_kwargs()
    if font_kwargs is None:
        log.error("No Cyrillic PDF font: install pymupdf-fonts (pip) or fonts-dejavu-core (apt)")
        yield ("error", "missing_font")
        return

    total_pages = len(doc)
    yield ("log", f"PDF: {total_pages} сторінок")

    max_pages = CFG.get("max_pdf_pages", 10)
    if total_pages > max_pages:
        doc.close()
        yield ("error", "pdf_too_many_pages",
               f"PDF занадто великий: {total_pages} сторінок "
               f"(максимум {max_pages})")
        return

    _begin_file_progress(stop_event, total_pages, "pages")
    yield ("meta", {"chars": None, "pages": total_pages})

    for page_num in range(total_pages):
        if stop_event.is_set():
            doc.close()
            yield ("stopped",)
            return

        page = doc[page_num]
        raw = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
        blocks = [b for b in raw["blocks"] if b["type"] == 0]

        items = []
        for block in blocks:
            lines_text = []
            fontsize = 11
            color = 0
            for line in block["lines"]:
                for span in line["spans"]:
                    if span["text"].strip():
                        lines_text.append(span["text"])
                        fontsize = span["size"]
                        color = span["color"]
            full_text = " ".join(lines_text).strip()
            if full_text:
                items.append((fitz.Rect(block["bbox"]), full_text, fontsize, color))

        pct = round((page_num + 1) / total_pages * 100)
        if not items:
            _advance_file_progress(stop_event)
            yield ("progress", f"Сторінка {page_num + 1}/{total_pages}", pct)
            continue

        for rect, _, _, _ in items:
            page.add_redact_annot(rect, fill=(1, 1, 1))
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

        for rect, text, fontsize, color_int in items:
            if stop_event.is_set():
                doc.close()
                yield ("stopped",)
                return

            try:
                translated = _translate_unit(text, lang_from, lang_to, stop_event)
            except Exception as e:
                doc.close()
                log.warning("PDF translation failed: %s", error_codes.describe(e))
                yield ("error", error_codes.code_for_exception(e), _translation_error_text(e))
                return

            if translated is None:
                doc.close()
                yield ("stopped",)
                return

            r = ((color_int >> 16) & 0xFF) / 255
            g = ((color_int >> 8) & 0xFF) / 255
            b = (color_int & 0xFF) / 255

            fs = max(fontsize - 0.5, 6)
            while fs >= 4:
                rc = page.insert_textbox(
                    rect, translated,
                    fontsize=fs,
                    color=(r, g, b),
                    align=0,
                    **font_kwargs,
                )
                if rc >= 0:
                    break
                fs = round(fs - 0.5, 1)
            else:
                page.insert_textbox(
                    rect, translated,
                    fontsize=4,
                    color=(r, g, b),
                    align=0,
                    **font_kwargs,
                )

        _advance_file_progress(stop_event)
        yield ("progress", f"Сторінка {page_num + 1}/{total_pages}", pct)

    out = io.BytesIO()
    doc.save(out, garbage=4, deflate=True)
    doc.close()
    yield ("done",
           f"{base_name}_translated.pdf",
           "application/pdf",
           out.getvalue())


def translate_txt_bytes(content, base_name, lang_from, lang_to, stop_event):
    """Per-paragraph TXT translation."""
    try:
        text = content.decode("utf-8", errors="replace")
    except Exception as e:
        log.warning("TXT decode failed: %s", error_codes.describe(e))
        yield ("error", "file_unreadable")
        return

    max_chars = CFG.get("max_chars", 30000)
    if len(text) > max_chars:
        yield ("error", "file_too_large",
               f"Файл занадто великий: {len(text)} символів "
               f"(максимум {max_chars})")
        return

    if not text.strip():
        yield ("error", "empty_file")
        return

    paragraphs = text.replace("\r\n", "\n").split("\n\n")
    total = len(paragraphs)
    yield ("log", f"TXT: {total} абзаців, {len(text)} символів")
    _begin_file_progress(stop_event, total, "paragraphs")
    yield ("meta", {"chars": len(text), "pages": None})

    translated_parts = []
    for i, para in enumerate(paragraphs, 1):
        if stop_event.is_set():
            yield ("stopped",)
            return

        if not para.strip():
            translated_parts.append(para)
            _advance_file_progress(stop_event)
            continue

        try:
            result = _translate_unit(para, lang_from, lang_to, stop_event)
        except Exception as e:
            log.warning("TXT translation failed: %s", error_codes.describe(e))
            yield ("error", error_codes.code_for_exception(e), _translation_error_text(e))
            return

        if result is None:
            yield ("stopped",)
            return

        translated_parts.append(result)
        _advance_file_progress(stop_event)
        yield ("progress", f"Абзац {i}/{total}", round(i / total * 100))

    final = "\n\n".join(translated_parts)
    yield ("done",
           f"{base_name}_translated.txt",
           "text/plain; charset=utf-8",
           final.encode("utf-8"))


def translate_pptx_bytes(content, base_name, lang_from, lang_to, stop_event):
    """Generator. Yields ('log'|'progress'|'error'|'stopped'|'done', ...)."""
    try:
        from pptx_translate import translate_pptx, _collect_all_segments as _pptx_segments
        from pptx import Presentation as _Prs
    except ImportError as e:
        log.error("PPTX module import failed: %s", error_codes.describe(e))
        yield ("error", "missing_dependency")
        return

    try:
        prs_check = _Prs(io.BytesIO(content))
        _, originals = _pptx_segments(prs_check)
    except Exception as e:
        log.warning("PPTX open failed: %s", error_codes.describe(e))
        yield ("error", "file_unreadable")
        return

    total_chars = sum(len(t) for t in originals)
    total_segs = len(originals)
    yield ("log", f"PPTX: {total_segs} сегментів, {total_chars} символів")

    if total_segs == 0:
        yield ("error", "no_text")
        return

    max_chars = CFG.get("max_chars", 30000)
    if total_chars > max_chars:
        yield ("error", "file_too_large",
               f"Файл занадто великий: {total_chars} символів "
               f"(максимум {max_chars})")
        return

    _begin_file_progress(stop_event, total_segs, "segments")
    yield ("meta", {"chars": total_chars, "pages": None})

    target_lang = lang_to if lang_to else "Ukrainian"
    chunk_size  = CFG.get("chunk_size",  3000)
    insert_mode = CFG.get("insert_mode", "replace")
    separator   = CFG.get("separator",   "\n")
    n_batches   = max(1, -(-total_chars // chunk_size))
    yield ("log", f"PPTX: ~{n_batches} запитів до моделі (режим: {insert_mode})")

    token_stats = {"tok_in": 0, "tok_out": 0}

    def translate_batch_with_progress(batch, lang, stop_ev):
        result = _translate_json_segments(batch, lang, stop_ev, token_stats=token_stats)
        _advance_file_progress(stop_ev, len(batch))
        return result

    try:
        translated_bytes = translate_pptx(
            content,
            target_lang,
            translate_batch_with_progress,
            stop_event,
            chunk_size=chunk_size,
            insert_mode=insert_mode,
            separator=separator,
        )
    except Exception as e:
        if stop_event.is_set():
            yield ("stopped",)
        else:
            log.warning("PPTX translation failed: %s", error_codes.describe(e))
            yield ("error", error_codes.code_for_exception(e), _translation_error_text(e))
        return

    if stop_event.is_set():
        yield ("stopped",)
        return

    yield ("progress", "Завершено", 100)
    yield ("stats", token_stats["tok_in"], token_stats["tok_out"])
    yield ("done",
           f"{base_name}_translated.pptx",
           "application/vnd.openxmlformats-officedocument.presentationml.presentation",
           translated_bytes)


def translate_xlsx_bytes(content, base_name, lang_from, lang_to, stop_event):
    """Generator. Yields ('log'|'progress'|'error'|'stopped'|'done', ...)."""
    try:
        from xlsx_translate import translate_xlsx, _collect_texts as _xlsx_texts
        import zipfile as _zf
    except ImportError as e:
        log.error("XLSX module import failed: %s", error_codes.describe(e))
        yield ("error", "missing_dependency")
        return

    try:
        with _zf.ZipFile(io.BytesIO(content), 'r') as zf:
            originals = _xlsx_texts(zf)
    except Exception as e:
        log.warning("XLSX open failed: %s", error_codes.describe(e))
        yield ("error", "file_unreadable")
        return

    total_chars = sum(len(t) for t in originals)
    total_segs = len(originals)
    yield ("log", f"XLSX: {total_segs} рядків, {total_chars} символів")

    if total_segs == 0:
        yield ("error", "no_text")
        return

    max_chars = CFG.get("max_chars", 30000)
    if total_chars > max_chars:
        yield ("error", "file_too_large",
               f"Файл занадто великий: {total_chars} символів "
               f"(максимум {max_chars})")
        return

    _begin_file_progress(stop_event, total_segs, "segments")
    yield ("meta", {"chars": total_chars, "pages": None})

    target_lang = lang_to if lang_to else "Ukrainian"
    chunk_size  = CFG.get("chunk_size",  3000)
    insert_mode = CFG.get("insert_mode", "replace")
    separator   = CFG.get("separator",   "\n")
    n_batches   = max(1, -(-total_chars // chunk_size))
    yield ("log", f"XLSX: ~{n_batches} запитів до моделі (режим: {insert_mode})")

    token_stats = {"tok_in": 0, "tok_out": 0}

    def translate_batch_with_progress(batch, lang, stop_ev):
        result = _translate_json_segments(batch, lang, stop_ev, token_stats=token_stats)
        _advance_file_progress(stop_ev, len(batch))
        return result

    try:
        translated_bytes = translate_xlsx(
            content,
            target_lang,
            translate_batch_with_progress,
            stop_event,
            chunk_size=chunk_size,
            insert_mode=insert_mode,
            separator=separator,
        )
    except Exception as e:
        if stop_event.is_set():
            yield ("stopped",)
        else:
            log.warning("XLSX translation failed: %s", error_codes.describe(e))
            yield ("error", error_codes.code_for_exception(e), _translation_error_text(e))
        return

    if stop_event.is_set():
        yield ("stopped",)
        return

    yield ("progress", "Завершено", 100)
    yield ("stats", token_stats["tok_in"], token_stats["tok_out"])
    yield ("done",
           f"{base_name}_translated.xlsx",
           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
           translated_bytes)


ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="UTF-8">
<title>Interpres-Atom — Адмін</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: sans-serif; background: #f5f5f5; padding: 24px; max-width: 1200px; margin: 0 auto; }
  h1 { font-size: 1.4rem; color: #333; }
  .card { background: white; border-radius: 8px; padding: 20px; box-shadow: 0 1px 4px rgba(0,0,0,.1); margin-bottom: 16px; }
  label { display: block; font-size: .85rem; color: #555; margin-bottom: 4px; }
  input[type=text], input[type=number], select, textarea { width: 100%; border: 1px solid #ddd; border-radius: 6px; padding: 8px 10px; font-size: .95rem; font-family: inherit; }
  textarea { resize: vertical; min-height: 60px; }
  select { background: white; cursor: pointer; }
  .btn-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  button { background: #2563eb; color: white; border: none; border-radius: 6px; padding: 10px 24px; font-size: 1rem; cursor: pointer; transition: background .2s; }
  button:hover { background: #1d4ed8; }
  .btn-save { background: #16a34a; }
  .btn-save:hover { background: #15803d; }
  .status { font-size: .8rem; color: #888; }
  .status.ok { color: #16a34a; }
  .status.err { color: #dc2626; }
  details { margin-top: 0; }
  summary { font-size: 1rem; font-weight: 600; color: #333; cursor: pointer; user-select: none; }
  summary:hover { color: #2563eb; }
  .settings-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 12px; }
  .settings-grid .full { grid-column: 1 / -1; }
  .back-link { display: inline-block; margin-bottom: 16px; font-size: .9rem; color: #2563eb; text-decoration: none; }
  .back-link:hover { text-decoration: underline; }
  .footer { margin-top: 24px; text-align: center; color: #6b7280; font-size: .8rem; }
  .settings-section { border: 1px solid #e5e7eb; border-radius: 8px; margin-top: 16px; overflow: hidden; }
  .settings-section-header { background: #f9fafb; padding: 10px 14px; font-size: .85rem; font-weight: 600; color: #374151; text-transform: uppercase; letter-spacing: .04em; border-bottom: 1px solid #e5e7eb; }
  .settings-section-body { padding: 14px; }
  .format-tabs { display: flex; gap: 4px; margin-bottom: 14px; }
  .format-tab { background: #f3f4f6; border: 1px solid #e5e7eb; border-radius: 6px; padding: 6px 18px; font-size: .875rem; color: #374151; cursor: pointer; transition: all .15s; }
  .format-tab:hover { background: #e5e7eb; }
  .format-tab.active { background: #2563eb; color: white; border-color: #2563eb; }
  button:disabled { opacity: .6; cursor: wait; }
  .page-heading { display:flex; align-items:center; justify-content:space-between; gap:16px; margin-bottom:16px; }
  .page-subtitle { color:#6b7280; font-size:.85rem; margin-top:4px; }
  .system-grid { display:grid; grid-template-columns:repeat(3, minmax(0, 1fr)); gap:1px; background:#e5e7eb; border:1px solid #e5e7eb; border-radius:7px; overflow:hidden; }
  .system-metric { min-width:0; background:#fff; padding:12px 14px; }
  .system-label { color:#6b7280; font-size:.72rem; text-transform:uppercase; }
  .system-value { color:#111827; font-size:.95rem; font-weight:600; margin-top:5px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .system-value.ok { color:#15803d; }
  .system-value.err { color:#dc2626; }
  .status-dot { display:inline-block; width:8px; height:8px; border-radius:50%; background:#9ca3af; margin-right:7px; }
  .status-dot.ok { background:#16a34a; }
  .status-dot.err { background:#dc2626; }
  .system-message { min-height:18px; margin-top:9px; color:#6b7280; font-size:.78rem; }
  .online-clients { display:flex; gap:12px; align-items:baseline; margin-top:10px; color:#374151; font-size:.8rem; }
  .online-clients-label { flex:0 0 auto; color:#6b7280; font-weight:600; }
  #system-user-ips { min-width:0; overflow-wrap:anywhere; font-family:monospace; }
  .gpu-chart-heading { display:flex; justify-content:space-between; align-items:end; gap:12px; margin-bottom:12px; }
  .gpu-chart-title { font-size:1rem; font-weight:600; color:#333; }
  .gpu-chart-controls { display:flex; gap:8px; align-items:end; }
  .gpu-chart-controls label { margin:0; min-width:110px; }
  .gpu-chart-wrap { position:relative; width:100%; height:260px; }
  #gpu-history-chart { display:block; width:100%; height:260px; }
  .gpu-metric-switch { display:flex; gap:2px; width:max-content; max-width:100%; margin-bottom:12px; padding:2px; overflow-x:auto; background:#f3f4f6; border:1px solid #e5e7eb; border-radius:6px; }
  .gpu-metric-button { flex:0 0 auto; padding:6px 12px; border-radius:4px; background:transparent; color:#4b5563; font-size:.8rem; }
  .gpu-metric-button:hover { background:#e5e7eb; }
  .gpu-metric-button.active { background:#2563eb; color:#fff; }
  .gpu-chart-footer { display:flex; justify-content:space-between; gap:12px; margin-top:10px; color:#6b7280; font-size:.78rem; }
  .stats-toolbar { display:grid; grid-template-columns:150px 150px minmax(180px, 1fr) auto; gap:8px; align-items:end; margin-bottom:10px; }
  .stats-toolbar label { margin:0; }
  .stats-count { color:#6b7280; font-size:.8rem; padding-bottom:9px; white-space:nowrap; }
  .dirty-badge { display:none; margin-left:8px; padding:2px 7px; border-radius:999px; background:#fef3c7; color:#92400e; font-size:.7rem; font-weight:500; }
  .dirty-badge.visible { display:inline-block; }
  @media (max-width: 700px) {
    body { padding: 14px; }
    .card { padding: 14px; }
    .settings-grid { grid-template-columns: 1fr; }
    .settings-grid .full { grid-column: auto; }
    .format-tabs { overflow-x: auto; padding-bottom: 4px; }
    .format-tab { flex: 0 0 auto; padding: 6px 14px; }
    #stats-summary { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; }
    .page-heading { align-items:flex-start; }
    .system-grid { grid-template-columns:repeat(2, minmax(0, 1fr)); }
    .online-clients { display:block; }
    #system-user-ips { margin-top:4px; }
    .gpu-chart-heading { align-items:flex-start; flex-direction:column; }
    .gpu-chart-controls { display:block; }
    .gpu-chart-controls label + label { margin-top:6px; }
    .gpu-chart-wrap, #gpu-history-chart { height:220px; }
    .gpu-chart-footer { display:block; }
    #gpu-chart-latest { display:block; margin-top:4px; }
    .stats-toolbar { grid-template-columns:1fr 1fr; }
    .stats-toolbar .stats-search { grid-column:1 / -1; }
  }
</style>
</head>
<body>
<a class="back-link" href="/">&#8592; На головну</a>
<div class="page-heading">
  <div>
    <h1>Interpres-Atom — Адміністрування</h1>
    <div class="page-subtitle">Стан сервісу, статистика та налаштування перекладу</div>
  </div>
  <div style="display:flex; gap:8px;">
    <button id="btn-refresh-status" onclick="refreshSystemStatus(true)">&#8635; Перевірити з'єднання</button>
    <button id="btn-logout" onclick="adminLogout()" style="background:#fff; color:#374151; border:1px solid #d1d5db;">Вийти</button>
  </div>
</div>

<!-- System status -->
<div class="card">
  <div class="system-grid">
    <div class="system-metric">
      <div class="system-label">Ollama</div>
      <div id="system-ollama" class="system-value"><span class="status-dot"></span>Перевіряю...</div>
    </div>
    <div class="system-metric">
      <div class="system-label">Модель</div>
      <div id="system-model" class="system-value">—</div>
    </div>
    <div class="system-metric">
      <div class="system-label">Завдання</div>
      <div id="system-jobs" class="system-value">—</div>
    </div>
    <div class="system-metric">
      <div class="system-label">Користувачі онлайн</div>
      <div id="system-users" class="system-value">—</div>
    </div>
    <div class="system-metric">
      <div class="system-label">GPU</div>
      <div id="system-gpu" class="system-value">Перевіряю...</div>
    </div>
    <div class="system-metric">
      <div class="system-label">Версія</div>
      <div id="system-version" class="system-value">v__APP_VERSION__</div>
    </div>
  </div>
  <div class="online-clients">
    <span class="online-clients-label">Активні IP-адреси</span>
    <span id="system-user-ips">—</span>
  </div>
  <div id="system-message" class="system-message" role="status" aria-live="polite"></div>
</div>

<!-- Announcement -->
<div class="card" id="announce-card">
  <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;">
    <div class="gpu-chart-title">Оголошення для користувачів</div>
    <label style="display:flex; align-items:center; gap:8px; margin:0; cursor:pointer;">
      <input type="checkbox" id="ann_enabled" onchange="annPreview()"> Показувати на головній сторінці
    </label>
  </div>
  <div style="margin-top:12px;">
    <label for="ann_text">Текст (лише звичайний текст; посилання http(s) стануть клікабельними)</label>
    <textarea id="ann_text" maxlength="500" rows="2" style="width:100%;" oninput="annPreview()"
      placeholder="Напр.: 18.12 з 13:00 до 14:00 сервіс перекладу буде недоступний через оновлення."></textarea>
    <div id="ann_counter" style="text-align:right; font-size:.75rem; color:#6b7280;">0 / 500</div>
  </div>
  <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:12px; margin-top:8px;">
    <div>
      <label for="ann_level">Важливість</label>
      <select id="ann_level" onchange="annPreview()">
        <option value="info">Інформація (синій)</option>
        <option value="warning">Попередження (жовтий)</option>
        <option value="critical">Критично (червоний, не закривається)</option>
      </select>
    </div>
    <div>
      <label for="ann_starts">Показувати з (необов'язково)</label>
      <input type="datetime-local" id="ann_starts">
    </div>
    <div>
      <label for="ann_ends">Показувати до (необов'язково)</label>
      <input type="datetime-local" id="ann_ends">
    </div>
    <div style="display:flex; align-items:end;">
      <label style="display:flex; align-items:center; gap:8px; margin:0; cursor:pointer;">
        <input type="checkbox" id="ann_dismissible" checked> Користувач може закрити
      </label>
    </div>
  </div>
  <div style="margin-top:12px; font-size:.75rem; color:#6b7280;">Попередній перегляд</div>
  <div id="ann_preview" style="margin-top:4px; padding:10px 14px; border-radius:10px; border:1px solid #e5e7eb; color:#6b7280; overflow-wrap:anywhere;">—</div>
  <div class="btn-row" style="margin-top:12px;">
    <button id="btn-save-ann" onclick="saveAnnouncement()">Зберегти оголошення</button>
    <span class="status" id="ann-status" role="status" aria-live="polite"></span>
  </div>
  <div id="ann_meta" style="margin-top:6px; font-size:.75rem; color:#6b7280;"></div>
</div>

<!-- GPU history -->
<div class="card">
  <div class="gpu-chart-heading">
    <div class="gpu-chart-title">Історія навантаження GPU</div>
    <div class="gpu-chart-controls">
      <label>Відеокарта
        <select id="gpu-history-device" onchange="drawGpuHistory()"></select>
      </label>
      <label>Період
        <select id="gpu-history-range" onchange="loadGpuHistory()">
          <option value="1">1 година</option>
          <option value="3" selected>3 години</option>
          <option value="6">6 годин</option>
        </select>
      </label>
    </div>
  </div>
  <div class="gpu-metric-switch" role="tablist" aria-label="Показник GPU">
    <button class="gpu-metric-button active" data-metric="utilization" onclick="setGpuHistoryMetric('utilization', this)" aria-selected="true">GPU</button>
    <button class="gpu-metric-button" data-metric="memory" onclick="setGpuHistoryMetric('memory', this)" aria-selected="false">VRAM</button>
    <button class="gpu-metric-button" data-metric="temperature" onclick="setGpuHistoryMetric('temperature', this)" aria-selected="false">Температура</button>
    <button class="gpu-metric-button" data-metric="power" onclick="setGpuHistoryMetric('power', this)" aria-selected="false">Потужність</button>
  </div>
  <div class="gpu-chart-wrap">
    <canvas id="gpu-history-chart" aria-label="Графік навантаження GPU"></canvas>
  </div>
  <div class="gpu-chart-footer">
    <span id="gpu-chart-axis-label">Завантаження GPU, %</span>
    <span id="gpu-chart-latest">Очікую дані...</span>
  </div>
</div>

<!-- Stats -->
<div class="card">
  <details id="stats-details" open>
    <summary>&#128202; Статистика</summary>
    <div style="margin-top:16px;">
      <div id="stats-summary" style="display:grid; grid-template-columns: repeat(7, 1fr); gap:10px; margin-bottom:14px;"></div>
      <div class="stats-toolbar">
        <label>Тип
          <select id="stats-filter-kind" onchange="renderStatsRows()">
            <option value="">Усі</option>
            <option value="text">Текст</option>
            <option value="file">Файл</option>
            <option value="polyglot">Polyglot</option>
          </select>
        </label>
        <label>Статус
          <select id="stats-filter-status" onchange="renderStatsRows()">
            <option value="">Усі</option>
            <option value="success">Успішно</option>
            <option value="error">Помилки</option>
            <option value="stopped">Зупинено</option>
          </select>
        </label>
        <label class="stats-search">Пошук
          <input type="text" id="stats-filter-search" placeholder="Файл, IP або мова" oninput="renderStatsRows()">
        </label>
        <span id="stats-filter-count" class="stats-count"></span>
      </div>
      <div style="overflow:auto; max-height:420px; border:1px solid #e2e8f0; border-radius:6px;">
        <table style="width:100%; border-collapse:collapse; font-size:.82rem;">
          <thead>
            <tr style="background:#f1f5f9; text-align:left;">
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Час</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">IP</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Тип</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Формат</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Мови</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Симв.</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Стор.</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Час, с</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Статус</th>
              <th style="padding:6px 8px; border-bottom:1px solid #e2e8f0; position:sticky; top:0; background:#f1f5f9; z-index:1;">Помилка</th>
            </tr>
          </thead>
          <tbody id="stats-tbody"></tbody>
        </table>
      </div>
      <div class="btn-row" style="margin-top:10px;">
        <button onclick="loadStats()" style="background:#6b7280;">&#8635; Оновити</button>
        <button onclick="clearStats()" style="background:#dc2626;">&#128465; Очистити статистику</button>
      </div>
    </div>
  </details>
</div>

<!-- Glossary -->
<div class="card">
  <details id="glossary-details">
    <summary>&#128218; Глосарій термінів <span id="glossary-summary" style="font-weight:normal; color:#64748b;"></span></summary>
    <p style="font-size:.9em; color:#475569;">Терміни з глосарію, знайдені в тексті, передаються моделі разом із запитом.
      Вбудовані словники: атомна енергетика, будівництво, проєктування. Власні терміни мають пріоритет над вбудованими.
      Формат CSV: <code>en,uk,domain,note</code> (або TBX).</p>
    <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
      <input type="file" id="glossary-file" accept=".csv,.tsv,.txt,.tbx,.xml">
      <select id="glossary-mode">
        <option value="merge">Додати до власних</option>
        <option value="replace">Замінити власні</option>
      </select>
      <button type="button" onclick="uploadGlossary()">Завантажити</button>
      <a href="/admin/glossary/export">Експорт власних (CSV)</a>
      <button type="button" onclick="clearGlossary()">Видалити власні</button>
      <span id="glossary-status" class="status"></span>
    </div>
    <div style="max-height:260px; overflow:auto; margin-top:8px;">
      <table style="width:100%; border-collapse:collapse; font-size:.85em;">
        <thead><tr><th style="text-align:left">EN</th><th style="text-align:left">UK</th><th style="text-align:left">Галузь</th><th style="text-align:left">Примітка</th></tr></thead>
        <tbody id="glossary-tbody"></tbody>
      </table>
    </div>
  </details>
</div>

<!-- Settings -->
<div class="card">
  <details id="settings-details">
    <summary>&#9881; Налаштування <span id="settings-dirty-badge" class="dirty-badge">Незбережені зміни</span></summary>

    <!-- 1. Підключення -->
    <div class="settings-section">
      <div class="settings-section-header">&#128268; Підключення до моделі</div>
      <div class="settings-section-body">
        <div class="settings-grid">
          <div class="full">
            <label>Ollama URL</label>
            <input type="text" id="cfg_base_url" placeholder="http://127.0.0.1:11434/v1" required>
          </div>
          <div class="full">
            <label>Модель для документів</label>
            <input type="text" id="cfg_model" placeholder="назва моделі" required>
          </div>
          <div class="full">
            <label>Модель за замовчуванням для тексту (Polyglot)</label>
            <input type="text" id="cfg_polyglot_model" placeholder="назва моделі" required>
          </div>
          <div>
            <label>Макс. токенів</label>
            <input type="number" id="cfg_max_tokens" min="128" max="32000" step="128" required>
          </div>
          <div>
            <label>Таймаут LLM (секунди)</label>
            <input type="number" id="cfg_llm_timeout" min="10" max="600" required>
          </div>
        </div>
      </div>
    </div>

    <!-- 2. Якість перекладу -->
    <div class="settings-section">
      <div class="settings-section-header">&#127919; Якість перекладу</div>
      <div class="settings-section-body">
        <div class="settings-grid">
          <div>
            <label>Temperature (0 — точно, 2 — творчо)</label>
            <input type="number" id="cfg_temperature" min="0" max="2" step="0.05" required>
          </div>
          <div>
            <label>Повторів при помилці (retry)</label>
            <input type="number" id="cfg_retry" min="1" max="6" step="1" required>
          </div>
          <div class="full">
            <label>Кастомна інструкція перекладу (необов'язково)</label>
            <textarea id="cfg_custom_prompt" placeholder="Наприклад: Зберігай технічні терміни без перекладу."></textarea>
          </div>
        </div>
      </div>
    </div>

    <!-- 3. Налаштування формату -->
    <div class="settings-section">
      <div class="settings-section-header">&#128196; Налаштування формату</div>
      <div class="settings-section-body">
        <div class="format-tabs">
          <button class="format-tab active" onclick="switchFormatTab('docx', this)">DOCX</button>
          <button class="format-tab" onclick="switchFormatTab('pptx', this)">PPTX</button>
          <button class="format-tab" onclick="switchFormatTab('xlsx', this)">XLSX</button>
          <button class="format-tab" onclick="switchFormatTab('pdf', this)">PDF</button>
          <button class="format-tab" onclick="switchFormatTab('txt', this)">TXT</button>
        </div>
        <!-- DOCX -->
        <div id="format-tab-docx" class="settings-grid">
          <div>
            <label>Режим вставки перекладу</label>
            <select id="cfg_insert_mode" onchange="toggleSeparator()">
              <option value="replace">replace — замінити оригінал</option>
              <option value="append">append — після оригіналу</option>
              <option value="prepend">prepend — перед оригіналом</option>
            </select>
          </div>
          <div id="cfg_separator_row">
            <label>Роздільник (append/prepend)</label>
            <input type="text" id="cfg_separator" placeholder="(новий рядок)">
          </div>
          <div class="full">
            <label>Розмір чанка (символів на запит до моделі)</label>
            <input type="number" id="cfg_chunk_size" min="500" max="20000" step="100" required>
          </div>
          <div class="full">
            <label>Макс. символів файлу (DOCX / PPTX / XLSX / TXT)</label>
            <input type="number" id="cfg_max_chars" min="1000" max="1000000" step="1000" required>
          </div>
          <div class="full">
            <label>Макс. фізичний розмір файлу (MB, усі формати)</label>
            <input type="number" id="cfg_max_upload_mb" min="1" max="500" step="1" required>
          </div>
        </div>
        <!-- PPTX -->
        <div id="format-tab-pptx" class="settings-grid" style="display:none">
          <div class="full" style="color:#6b7280;font-size:.875rem;padding:4px 0;">
            PPTX використовує ті самі налаштування що й DOCX: режим вставки, роздільник, розмір чанка та ліміт символів.
          </div>
        </div>
        <!-- XLSX -->
        <div id="format-tab-xlsx" class="settings-grid" style="display:none">
          <div class="full" style="color:#6b7280;font-size:.875rem;padding:4px 0;">
            XLSX використовує ті самі налаштування що й DOCX: режим вставки, роздільник, розмір чанка та ліміт символів.
          </div>
        </div>
        <!-- PDF -->
        <div id="format-tab-pdf" class="settings-grid" style="display:none">
          <div>
            <label>Макс. сторінок PDF</label>
            <input type="number" id="cfg_max_pdf_pages" min="1" max="500" step="1" required>
          </div>
        </div>
        <!-- TXT -->
        <div id="format-tab-txt" class="settings-grid" style="display:none">
          <div class="full" style="color:#6b7280;font-size:.875rem;padding:4px 0;">
            TXT використовує ліміт символів та розмір чанка з вкладки DOCX.
          </div>
        </div>
      </div>
    </div>

    <div class="btn-row" style="margin-top:16px;">
      <button id="btn-save-settings" class="btn-save" onclick="saveSettings()">Зберегти</button>
      <button id="btn-reset-settings" onclick="resetSettings()" style="background:#6b7280;">Скинути до стандартних</button>
      <span class="status" id="cfg-status" role="status" aria-live="polite"></span>
    </div>
  </details>
</div>

<div class="footer">Interpres-Atom v__APP_VERSION__</div>

<script>
let cfgStatusTimer = null;
let settingsDirty = false;
let statsRows = [];
let gpuHistoryPoints = [];
let gpuHistoryMetric = 'utilization';

const GPU_HISTORY_METRICS = {
  utilization: {
    label: 'Завантаження GPU', unit: '%', color: '#2563eb', max: 100,
    value: point => point.utilization_percent,
  },
  memory: {
    label: 'Використання VRAM', unit: '%', color: '#16a34a', max: 100,
    value: point => point.memory_total_mib
      ? point.memory_used_mib / point.memory_total_mib * 100 : NaN,
  },
  temperature: {
    label: 'Температура', unit: '°C', color: '#dc2626', max: 100,
    value: point => point.temperature_c,
  },
  power: {
    label: 'Потужність', unit: 'W', color: '#9333ea', max: null,
    value: point => point.power_w,
  },
};

function setGpuHistoryMetric(metric, button) {
  if (!GPU_HISTORY_METRICS[metric]) return;
  gpuHistoryMetric = metric;
  document.querySelectorAll('.gpu-metric-button').forEach(item => {
    const active = item === button;
    item.classList.toggle('active', active);
    item.setAttribute('aria-selected', String(active));
  });
  drawGpuHistory();
}

function escapeHtml(value) {
  const chars = {'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'};
  return String(value ?? '').replace(/[&<>"']/g, ch => chars[ch]);
}

async function loadGpuHistory() {
  const hours = document.getElementById('gpu-history-range').value;
  try {
    const data = await fetchJson(`/admin/gpu-history?hours=${hours}`);
    gpuHistoryPoints = Array.isArray(data.points) ? data.points : [];
    const device = document.getElementById('gpu-history-device');
    const selected = device.value;
    const devices = new Map();
    gpuHistoryPoints.forEach(point => devices.set(String(point.gpu_index), point.name));
    device.replaceChildren();
    if (!devices.size) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = 'Немає даних';
      device.appendChild(option);
    } else {
      devices.forEach((name, index) => {
        const option = document.createElement('option');
        option.value = index;
        option.textContent = `GPU ${index}: ${name}`;
        device.appendChild(option);
      });
      if (devices.has(selected)) device.value = selected;
    }
    drawGpuHistory();
  } catch (error) {
    gpuHistoryPoints = [];
    document.getElementById('gpu-chart-latest').textContent = 'Не вдалося завантажити історію';
    drawGpuHistory();
  }
}

function drawGpuHistory() {
  const canvas = document.getElementById('gpu-history-chart');
  const width = Math.max(1, canvas.clientWidth);
  const height = canvas.clientHeight;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);

  const selectedGpu = document.getElementById('gpu-history-device').value;
  const points = gpuHistoryPoints.filter(point => String(point.gpu_index) === selectedGpu);
  const latestLabel = document.getElementById('gpu-chart-latest');
  const metric = GPU_HISTORY_METRICS[gpuHistoryMetric];
  document.getElementById('gpu-chart-axis-label').textContent = `${metric.label}, ${metric.unit}`;
  canvas.setAttribute('aria-label', `${metric.label} за вибраний період`);
  if (!points.length) {
    ctx.fillStyle = '#6b7280';
    ctx.font = '13px sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText('Дані з’являться після першого збору показників', width / 2, height / 2);
    latestLabel.textContent = 'Очікую дані...';
    return;
  }

  const padding = {left:42, right:14, top:12, bottom:28};
  const plotWidth = width - padding.left - padding.right;
  const plotHeight = height - padding.top - padding.bottom;
  const hours = Number(document.getElementById('gpu-history-range').value);
  const timeEnd = Date.now() / 1000;
  const timeStart = timeEnd - hours * 3600;
  const values = points.map(metric.value).filter(Number.isFinite);
  const yMax = metric.max || Math.max(
    50,
    Math.ceil(Math.max(...values, 1) * 1.2 / 50) * 50,
  );
  const x = timestamp => padding.left + ((timestamp - timeStart) / (timeEnd - timeStart)) * plotWidth;
  const y = value => padding.top + plotHeight - (Math.max(0, Math.min(yMax, value)) / yMax) * plotHeight;

  ctx.font = '11px sans-serif';
  ctx.lineWidth = 1;
  for (let step = 0; step <= 4; step += 1) {
    const value = yMax * step / 4;
    const lineY = y(value);
    ctx.strokeStyle = '#e5e7eb';
    ctx.beginPath();
    ctx.moveTo(padding.left, lineY);
    ctx.lineTo(width - padding.right, lineY);
    ctx.stroke();
    ctx.fillStyle = '#6b7280';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(Math.round(value)), padding.left - 7, lineY);
  }
  for (let step = 0; step <= 4; step += 1) {
    const timestamp = timeStart + (timeEnd - timeStart) * step / 4;
    const lineX = x(timestamp);
    ctx.fillStyle = '#6b7280';
    ctx.textAlign = step === 0 ? 'left' : (step === 4 ? 'right' : 'center');
    ctx.textBaseline = 'top';
    ctx.fillText(
      new Date(timestamp * 1000).toLocaleTimeString('uk-UA', {hour:'2-digit', minute:'2-digit'}),
      lineX,
      height - padding.bottom + 8,
    );
  }

  function drawLine() {
    ctx.strokeStyle = metric.color;
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    let drawing = false;
    points.forEach(point => {
      const value = metric.value(point);
      if (!Number.isFinite(value)) {
        drawing = false;
        return;
      }
      const pointX = x(point.timestamp);
      const pointY = y(value);
      if (drawing) ctx.lineTo(pointX, pointY);
      else ctx.moveTo(pointX, pointY);
      drawing = true;
    });
    ctx.stroke();
  }

  drawLine();

  const latest = points[points.length - 1];
  const latestValue = metric.value(latest);
  latestLabel.textContent = Number.isFinite(latestValue)
    ? `Останнє значення: ${latestValue.toFixed(gpuHistoryMetric === 'power' ? 1 : 0)} ${metric.unit}`
    : 'Останнє значення: n/a';
}

function apiErrorMessage(data, status) {
  if (Array.isArray(data?.detail)) {
    return data.detail.map(item => {
      const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : 'поле';
      return `${field}: ${item.msg}`;
    }).join('; ');
  }
  return data?.error || data?.detail || `HTTP ${status}`;
}

async function loadGlossary() {
  try {
    const d = await fetchJson('/admin/glossary');
    document.getElementById('glossary-summary').textContent =
      `— ${d.active_terms} активних (вбудованих ${d.builtin_terms}, власних ${d.custom_terms})` +
      (d.enabled ? '' : ' · вимкнено');
    document.getElementById('glossary-tbody').innerHTML = d.custom.map(e =>
      `<tr><td>${escapeHtml(e.en)}</td><td>${escapeHtml(e.uk)}</td><td>${escapeHtml(e.domain)}</td><td>${escapeHtml(e.note)}</td></tr>`
    ).join('') || '<tr><td colspan="4" style="color:#94a3b8">Власних термінів немає</td></tr>';
  } catch (e) {
    document.getElementById('glossary-status').textContent = e.message;
  }
}

async function uploadGlossary() {
  const input = document.getElementById('glossary-file');
  const status = document.getElementById('glossary-status');
  if (!input.files.length) { status.textContent = 'Оберіть файл'; return; }
  const form = new FormData();
  form.append('file', input.files[0]);
  form.append('mode', document.getElementById('glossary-mode').value);
  try {
    const d = await fetchJson('/admin/glossary', {method: 'POST', body: form});
    status.textContent = `Збережено: ${d.custom_terms} власних термінів`;
    input.value = '';
    loadGlossary();
  } catch (e) { status.textContent = 'Помилка: ' + e.message; }
}

async function clearGlossary() {
  const status = document.getElementById('glossary-status');
  if (!confirm('Видалити всі власні терміни глосарію?')) return;
  try {
    await fetchJson('/admin/glossary/clear', {method: 'POST'});
    status.textContent = 'Власні терміни видалено';
    loadGlossary();
  } catch (e) { status.textContent = 'Помилка: ' + e.message; }
}

document.addEventListener('DOMContentLoaded', loadGlossary);

async function fetchJson(url, options) {
  const response = await fetch(url, options);
  const text = await response.text();
  let data = {};
  if (text) {
    try { data = JSON.parse(text); }
    catch { throw new Error(`Некоректна відповідь сервера (HTTP ${response.status})`); }
  }
  if (!response.ok) throw new Error(apiErrorMessage(data, response.status));
  return data;
}

function setConfigStatus(text, type = '', clearAfter = 0) {
  const status = document.getElementById('cfg-status');
  clearTimeout(cfgStatusTimer);
  status.textContent = text;
  status.className = 'status' + (type ? ' ' + type : '');
  if (clearAfter) {
    cfgStatusTimer = setTimeout(() => {
      status.textContent = '';
      status.className = 'status';
    }, clearAfter);
  }
}

function setSettingsDirty(dirty) {
  settingsDirty = dirty;
  document.getElementById('settings-dirty-badge').classList.toggle('visible', dirty);
}

function collectCfg() {
  return {
    base_url:      document.getElementById('cfg_base_url').value.trim(),
    model:         document.getElementById('cfg_model').value.trim(),
    polyglot_model: document.getElementById('cfg_polyglot_model').value.trim(),
    max_tokens:    parseInt(document.getElementById('cfg_max_tokens').value),
    llm_timeout:   parseInt(document.getElementById('cfg_llm_timeout').value),
    chunk_size:    parseInt(document.getElementById('cfg_chunk_size').value),
    max_pdf_pages: parseInt(document.getElementById('cfg_max_pdf_pages').value),
    max_chars:     parseInt(document.getElementById('cfg_max_chars').value),
    max_upload_mb: parseInt(document.getElementById('cfg_max_upload_mb').value),
    temperature:   parseFloat(document.getElementById('cfg_temperature').value),
    retry:         parseInt(document.getElementById('cfg_retry').value),
    insert_mode:   document.getElementById('cfg_insert_mode').value,
    separator:     document.getElementById('cfg_separator').value,
    custom_prompt: document.getElementById('cfg_custom_prompt').value,
  };
}

async function adminLogout() {
  // Basic auth has no real logout: replace the browser's cached credentials
  // with invalid ones, then leave the admin area.
  try {
    await fetch('/admin/logout', {
      headers: { Authorization: 'Basic ' + btoa('logout:logout') },
      cache: 'no-store',
    });
  } catch (_) {}
  window.location.href = '/';
}

const ANN_STYLES = {
  info: ['#eff6ff', '#bfdbfe', '#1e3a8a', 'ℹ'],
  warning: ['#fffbeb', '#fde68a', '#92400e', '⚠'],
  critical: ['#fef2f2', '#fecaca', '#991b1b', '⛔'],
};

function annPreview() {
  const text = document.getElementById('ann_text').value;
  const level = document.getElementById('ann_level').value;
  const enabled = document.getElementById('ann_enabled').checked;
  const dismiss = document.getElementById('ann_dismissible');
  dismiss.disabled = level === 'critical';
  if (level === 'critical') dismiss.checked = false;
  document.getElementById('ann_counter').textContent = `${text.length} / 500`;
  const box = document.getElementById('ann_preview');
  const [bg, border, color, icon] = ANN_STYLES[level] || ANN_STYLES.info;
  if (!text.trim()) {
    box.style.cssText += ';background:#fff;border-color:#e5e7eb;color:#6b7280;';
    box.textContent = '—';
    return;
  }
  box.style.background = bg; box.style.borderColor = border; box.style.color = color;
  box.style.opacity = enabled ? '1' : '.55';
  box.textContent = `${icon}  ${text.split(/\s+/).join(' ')}` + (enabled ? '' : '   (вимкнено)');
}

function annSetStatus(text, color) {
  const el = document.getElementById('ann-status');
  el.textContent = text; el.style.color = color || '';
}

function annToInput(iso) {
  // UTC ISO from the server -> value for <input type="datetime-local">.
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return '';
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function annFromInput(value) {
  // Local time typed by the admin -> UTC ISO, independent of server time zone.
  if (!value) return null;
  const d = new Date(value);
  return isNaN(d) ? null : d.toISOString();
}

function annMeta(a, pub) {
  const parts = [];
  if (a.updated_at) parts.push(`Збережено: ${new Date(a.updated_at).toLocaleString('uk-UA')}`);
  if (a.enabled && pub) parts.push(pub.active ? 'Зараз показується користувачам' : 'Зараз не показується (поза вказаним часом)');
  document.getElementById('ann_meta').textContent = parts.join(' · ');
}

async function loadAnnouncementAdmin() {
  try {
    const [a, pub] = await Promise.all([
      fetchJson('/admin/announcement'), fetchJson('/announcement'),
    ]);
    document.getElementById('ann_enabled').checked = !!a.enabled;
    document.getElementById('ann_text').value = a.text || '';
    document.getElementById('ann_level').value = a.level || 'info';
    document.getElementById('ann_dismissible').checked = a.dismissible !== false;
    document.getElementById('ann_starts').value = annToInput(a.starts_at);
    document.getElementById('ann_ends').value = annToInput(a.ends_at);
    annPreview();
    annMeta(a, pub);
  } catch (e) {
    annSetStatus('Не вдалося завантажити: ' + e.message, '#dc2626');
  }
}

async function saveAnnouncement() {
  const btn = document.getElementById('btn-save-ann');
  btn.disabled = true;
  annSetStatus('Зберігаю...');
  try {
    const body = {
      enabled: document.getElementById('ann_enabled').checked,
      text: document.getElementById('ann_text').value,
      level: document.getElementById('ann_level').value,
      dismissible: document.getElementById('ann_dismissible').checked,
      starts_at: annFromInput(document.getElementById('ann_starts').value),
      ends_at: annFromInput(document.getElementById('ann_ends').value),
    };
    const res = await fetchJson('/admin/announcement', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    });
    annSetStatus('Збережено', '#15803d');
    annMeta(res.announcement, res.public);
  } catch (e) {
    annSetStatus('Помилка: ' + e.message, '#dc2626');
  } finally {
    btn.disabled = false;
  }
}

async function refreshSystemStatus(manual = false) {
  const button = document.getElementById('btn-refresh-status');
  const message = document.getElementById('system-message');
  if (manual) button.disabled = true;
  message.textContent = manual ? 'Перевіряю підключення...' : '';
  try {
    const data = await fetchJson('/admin/status');
    const ollama = document.getElementById('system-ollama');
    ollama.className = 'system-value ' + (data.ollama_ok ? 'ok' : 'err');
    ollama.innerHTML = `<span class="status-dot ${data.ollama_ok ? 'ok' : 'err'}"></span>${data.ollama_ok ? 'Доступна' : 'Недоступна'}`;

    const model = document.getElementById('system-model');
    model.textContent = data.model || 'Не вибрана';
    model.title = data.model || '';
    model.className = 'system-value ' + (data.model_available ? 'ok' : 'err');
    document.getElementById('system-jobs').textContent = `${data.active_jobs} активних · ${data.queued_jobs} у черзі`;
    document.getElementById('system-users').textContent = data.online_users;
    const clients = Array.isArray(data.online_clients) ? data.online_clients : [];
    document.getElementById('system-user-ips').textContent = clients.length
      ? clients.map(client => `${client.ip} (${client.sessions})`).join(' · ')
      : 'Немає активних підключень';
    const gpuElement = document.getElementById('system-gpu');
    const gpus = data.gpu && Array.isArray(data.gpu.gpus) ? data.gpu.gpus : [];
    if (data.gpu && data.gpu.available && data.gpu.source === 'ollama' && gpus.length) {
      const used = gpus[0].memory_used_mib == null ? 0 : gpus[0].memory_used_mib / 1024;
      const total = gpus[0].memory_total_mib ? ` / ${(gpus[0].memory_total_mib / 1024).toFixed(1)}` : '';
      const models = Array.isArray(data.gpu.models) ? data.gpu.models : [];
      gpuElement.textContent = models.length
        ? `VRAM ${used.toFixed(1)}${total} GB · ${models.map(m => m.name).join(', ')}`
        : 'Модель не завантажена у VRAM';
      gpuElement.title = 'Дані з Ollama /api/ps: GPU на сервері Ollama. '
        + 'Завантаження, температура й потужність недоступні без nvidia-smi на цьому хості.';
      gpuElement.className = 'system-value ok';
    } else if (data.gpu && data.gpu.available && gpus.length) {
      gpuElement.textContent = gpus.map(gpu => {
        const load = gpu.utilization_percent == null ? 'n/a' : `${gpu.utilization_percent}%`;
        const used = gpu.memory_used_mib == null ? '?' : (gpu.memory_used_mib / 1024).toFixed(1);
        const total = gpu.memory_total_mib == null ? '?' : (gpu.memory_total_mib / 1024).toFixed(1);
        const temp = gpu.temperature_c == null ? 'n/a' : `${gpu.temperature_c}°C`;
        const power = gpu.power_w == null ? 'n/a' : `${gpu.power_w} W`;
        return `${load} · ${used}/${total} GB · ${temp} · ${power}`;
      }).join(' | ');
      gpuElement.title = gpus.map(gpu => `GPU ${gpu.index}: ${gpu.name}`).join('\n');
      gpuElement.className = 'system-value ok';
    } else {
      gpuElement.textContent = 'Недоступно';
      gpuElement.title = data.gpu?.error || '';
      gpuElement.className = 'system-value';
    }
    document.getElementById('system-version').textContent = 'v' + data.version;

    if (!data.ollama_ok) {
      message.textContent = 'Ollama недоступна: ' + (data.ollama_error || 'невідома помилка');
      message.style.color = '#dc2626';
    } else if (!data.model_available) {
      message.textContent = `Ollama відповіла за ${data.ollama_latency_ms} мс, але вибрану модель не знайдено серед ${data.models_count} моделей.`;
      message.style.color = '#b45309';
    } else {
      message.textContent = `З'єднання справне · ${data.ollama_latency_ms} мс · моделей: ${data.models_count}`;
      message.style.color = '#15803d';
    }
    message.textContent += ` · перевірено о ${new Date().toLocaleTimeString('uk-UA')}`;
  } catch (error) {
    document.getElementById('system-ollama').className = 'system-value err';
    document.getElementById('system-ollama').innerHTML = '<span class="status-dot err"></span>Помилка';
    message.textContent = 'Не вдалося отримати стан сервера: ' + error.message
      + ` · ${new Date().toLocaleTimeString('uk-UA')}`;
    message.style.color = '#dc2626';
  } finally {
    button.disabled = false;
  }
}

function toggleSeparator() {
  const mode = document.getElementById('cfg_insert_mode').value;
  document.getElementById('cfg_separator_row').style.display = (mode === 'replace') ? 'none' : '';
}

function switchFormatTab(tab, btn) {
  ['docx','pptx','xlsx','pdf','txt'].forEach(t => {
    document.getElementById('format-tab-' + t).style.display = (t === tab) ? '' : 'none';
  });
  document.querySelectorAll('.format-tab').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
}

function applyCfg(cfg) {
  document.getElementById('cfg_base_url').value      = cfg.base_url      ?? '';
  document.getElementById('cfg_model').value         = cfg.model         ?? '';
  document.getElementById('cfg_polyglot_model').value = cfg.polyglot_model ?? '';
  document.getElementById('cfg_max_tokens').value    = cfg.max_tokens    ?? 4096;
  document.getElementById('cfg_llm_timeout').value   = cfg.llm_timeout   ?? 180;
  document.getElementById('cfg_chunk_size').value    = cfg.chunk_size    ?? 3000;
  document.getElementById('cfg_max_pdf_pages').value = cfg.max_pdf_pages ?? 10;
  document.getElementById('cfg_max_chars').value     = cfg.max_chars     ?? 30000;
  document.getElementById('cfg_max_upload_mb').value = cfg.max_upload_mb ?? 50;
  document.getElementById('cfg_temperature').value   = cfg.temperature   ?? 0.1;
  document.getElementById('cfg_retry').value         = cfg.retry         ?? 2;
  document.getElementById('cfg_insert_mode').value   = cfg.insert_mode   ?? 'replace';
  document.getElementById('cfg_separator').value     = cfg.separator     ?? '\n';
  document.getElementById('cfg_custom_prompt').value = cfg.custom_prompt ?? '';
  toggleSeparator();
}

async function loadSettings() {
  try {
    applyCfg(await fetchJson('/config'));
    setSettingsDirty(false);
  } catch (error) {
    setConfigStatus('Не вдалося завантажити налаштування: ' + error.message, 'err');
  }
}

async function saveSettings() {
  const invalid = [...document.querySelectorAll('#settings-details input[required]')]
    .find(input => !input.checkValidity());
  if (invalid) {
    invalid.reportValidity();
    setConfigStatus('Перевірте виділене поле', 'err');
    return;
  }

  const cfg = collectCfg();
  const button = document.getElementById('btn-save-settings');
  button.disabled = true;
  setConfigStatus('Зберігаю...');
  try {
    await fetchJson('/config', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify(cfg),
    });
    setSettingsDirty(false);
    setConfigStatus('Збережено', 'ok', 3000);
  } catch (error) {
    setConfigStatus('Помилка: ' + error.message, 'err');
  } finally {
    button.disabled = false;
  }
}

async function resetSettings() {
  const button = document.getElementById('btn-reset-settings');
  button.disabled = true;
  try {
    applyCfg(await fetchJson('/config/defaults'));
    setSettingsDirty(true);
    setConfigStatus('Стандартні значення завантажено. Натисніть «Зберегти».', 'ok');
  } catch (error) {
    setConfigStatus('Помилка: ' + error.message, 'err');
  } finally {
    button.disabled = false;
  }
}

async function loadStats() {
  try {
    const d = await fetchJson('/admin/stats?limit=100');
    const s = d.summary || {};
    const cards = [
      ['Всього', s.total ?? 0], ['Успішно', s.success ?? 0],
      ['Помилки', s.errors ?? 0], ['Зупинено', s.stopped ?? 0],
      ['Символів', s.total_chars ?? 0], ['Сторінок', s.total_pages ?? 0],
      ['Секунд', Math.round(s.total_seconds ?? 0)],
    ];
    document.getElementById('stats-summary').innerHTML = cards.map(([k, v]) =>
      `<div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:10px;">
         <div style="font-size:.7rem; color:#64748b; text-transform:uppercase;">${escapeHtml(k)}</div>
         <div style="font-size:1.2rem; font-weight:600; color:#1e293b; margin-top:2px;">${escapeHtml(v)}</div>
       </div>`).join('');
    statsRows = d.recent || [];
    renderStatsRows();
  } catch(e) {
    document.getElementById('stats-tbody').innerHTML = `<tr><td colspan="10" style="padding:10px; color:#dc2626;">Помилка: ${escapeHtml(e.message || e)}</td></tr>`;
  }
}

function renderStatsRows() {
  const kind = document.getElementById('stats-filter-kind').value;
  const status = document.getElementById('stats-filter-status').value;
  const query = document.getElementById('stats-filter-search').value.trim().toLowerCase();
  const filtered = statsRows.filter(row => {
    if (kind && row.kind !== kind) return false;
    if (status && row.status !== status) return false;
    if (!query) return true;
    const haystack = [row.file_ext, row.ip, row.lang_from, row.lang_to, row.error]
      .map(value => String(value ?? '').toLowerCase()).join(' ');
    return haystack.includes(query);
  });

  const statusLabels = {success:'Успішно', error:'Помилка', stopped:'Зупинено'};
  const kindLabels = {text:'Текст', file:'Файл', polyglot:'Polyglot'};
  const statusColors = {success:'#16a34a', error:'#dc2626', stopped:'#f59e0b'};
  const rows = filtered.map(r => {
      const t = (r.timestamp||'').replace('T',' ').slice(5,19);
      return `<tr>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9;">${escapeHtml(t)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9;">${escapeHtml(r.ip)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9;">${escapeHtml(kindLabels[r.kind] || r.kind)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9; white-space:nowrap;">${escapeHtml(r.file_ext)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9;">${escapeHtml(r.lang_from)}→${escapeHtml(r.lang_to)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9; text-align:right;">${escapeHtml(r.chars)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9; text-align:right;">${escapeHtml(r.pages)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9; text-align:right;">${escapeHtml(r.duration)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9; color:${statusColors[r.status]||'#64748b'}; font-weight:500;">${escapeHtml(statusLabels[r.status] || r.status)}</td>
        <td style="padding:5px 8px; border-bottom:1px solid #f1f5f9; color:#dc2626; max-width:320px; white-space:normal; overflow-wrap:anywhere;" title="${escapeHtml(r.error)}">${escapeHtml(r.error)}</td>
      </tr>`;
    }).join('');
  document.getElementById('stats-tbody').innerHTML = rows || '<tr><td colspan="10" style="padding:20px; text-align:center; color:#94a3b8;">Немає даних за вибраними фільтрами</td></tr>';
  document.getElementById('stats-filter-count').textContent = `Показано ${filtered.length} із ${statsRows.length}`;
}

async function clearStats() {
  if (!confirm('Видалити всю статистику?')) return;
  try {
    await fetchJson('/admin/stats/clear', { method: 'POST' });
    await loadStats();
  } catch (error) {
    document.getElementById('stats-tbody').innerHTML = `<tr><td colspan="10" style="padding:10px; color:#dc2626;">Помилка: ${escapeHtml(error.message)}</td></tr>`;
  }
}

document.getElementById('stats-details').addEventListener('toggle', e => {
  if (e.target.open) loadStats();
});

document.querySelectorAll('#settings-details input, #settings-details select, #settings-details textarea')
  .forEach(element => {
    element.addEventListener('input', () => setSettingsDirty(true));
    element.addEventListener('change', () => setSettingsDirty(true));
  });

window.addEventListener('beforeunload', event => {
  if (!settingsDirty) return;
  event.preventDefault();
  event.returnValue = '';
});

loadSettings();
loadStats();
loadGpuHistory();
refreshSystemStatus();
loadAnnouncementAdmin();
setInterval(refreshSystemStatus, 15000);
setInterval(loadGpuHistory, 60000);
window.addEventListener('resize', drawGpuHistory);
</script>
</body>
</html>""".replace("__APP_VERSION__", APP_VERSION)


class TranslateRequest(BaseModel):
    text: str
    lang_from: str = "auto"
    lang_to: str


class TranslateHtmlRequest(BaseModel):
    html: str
    lang_from: str = "auto"
    lang_to: str


class ConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(min_length=1, max_length=2048)
    model: str = Field(min_length=1, max_length=256)
    # left out by older clients: the value stays as it is
    polyglot_model: str = Field(default="", max_length=256)
    max_tokens: int = Field(ge=128, le=32000)
    llm_timeout: int = Field(ge=10, le=600)
    chunk_size: int = Field(ge=500, le=20000)
    max_pdf_pages: int = Field(ge=1, le=500)
    max_chars: int = Field(ge=1000, le=1000000)
    max_upload_mb: int = Field(ge=1, le=500)
    temperature: float = Field(ge=0, le=2)
    retry: int = Field(ge=1, le=6)
    insert_mode: str = Field(pattern="^(replace|append|prepend)$")
    separator: str = Field(max_length=100)
    custom_prompt: str = Field(max_length=10000)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
_STATIC_FILES = frozenset(("app.css", "theme.js", "app.js", "common.js", "detect.js",
                           "text.js", "documents.js"))
# the page can load and call nothing but this server
_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@app.get("/static/{name}")
def static_file(name: str):
    """Scripts and styles of the user page; it needs no internet access."""
    if name not in _STATIC_FILES:
        return JSONResponse({"error": "not found"}, status_code=404)
    with open(os.path.join(STATIC_DIR, name), "rb") as fh:
        data = fh.read()
    # asked for on every load: after an update nobody keeps an old script
    return Response(content=data, media_type=_STATIC_TYPES[os.path.splitext(name)[1]],
                    headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(STATIC_DIR, "index.html"), encoding="utf-8") as fh:
        return HTMLResponse(fh.read().replace("__APP_VERSION__", APP_VERSION),
                            headers=_PAGE_HEADERS)


@app.get("/admin", response_class=HTMLResponse)
def admin():
    return ADMIN_HTML


@app.get("/admin/status")
def admin_status():
    current_model = CFG.get("model", "")
    started = time.perf_counter()
    ollama_ok = False
    models = []
    error = None
    try:
        resp = _llm_get_tags(timeout=5)
        if resp.status_code == 200:
            models = [m.get("name", "") for m in resp.json().get("models", [])]
            ollama_ok = True
        else:
            error = f"HTTP {resp.status_code}"
    except Exception as exc:
        error = str(exc)

    online_users, online_clients = _online_sessions_snapshot()
    gpu = _gpu_status()
    return JSONResponse({
        "version": APP_VERSION,
        "ollama_ok": ollama_ok,
        "ollama_latency_ms": round((time.perf_counter() - started) * 1000),
        "ollama_error": error,
        "model": current_model,
        "model_available": current_model in models,
        "models_count": len(models),
        "online_users": online_users,
        "online_clients": online_clients,
        "gpu": gpu,
        "active_jobs": len(_active),
        "stored_results": len(_results),
        "input_memory": _input_budget.snapshot(),
        "parse_memory": _parse_budget.snapshot(),
        "queued_jobs": _llm.stats()["waiting"],
        "llm_slots": _llm.stats(),
        "jobs_by_kind": _active.count_by_kind(),
    })


@app.get("/admin/stats")
def admin_stats(limit: int = 100):
    limit = max(1, min(limit, 1000))
    return JSONResponse({
        "summary": get_stats_summary(),
        "recent": get_recent_stats(limit),
    })


@app.get("/admin/glossary")
def admin_glossary():
    custom = _custom_glossary_entries()
    builtin = glossary_mod.load_dir(GLOSSARY_DIR)
    domains: dict[str, int] = {}
    for e in builtin:
        domains[e.domain or "—"] = domains.get(e.domain or "—", 0) + 1
    return JSONResponse({
        "enabled": GLOSSARY_ENABLED,
        "active_terms": len(GLOSSARY),
        "builtin_terms": len(builtin),
        "builtin_domains": domains,
        "custom_terms": len(custom),
        "custom": [{"en": e.en, "uk": e.uk, "domain": e.domain, "note": e.note}
                   for e in custom[:500]],
    })


@app.post("/admin/glossary")
async def admin_glossary_upload(file: UploadFile = File(...), mode: str = Form("merge")):
    """Upload a CSV/TBX glossary; ``mode`` is ``merge`` (default) or ``replace``."""
    data = await _read_upload_limited(file, 5 * 1024 * 1024)
    await file.close()
    if data is None:
        return JSONResponse({"error": "Файл глосарію завеликий (максимум 5 MB)"}, status_code=413)
    try:
        entries = glossary_mod.parse_file(file.filename or "", data)
    except (glossary_mod.GlossaryError, UnicodeDecodeError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not entries:
        return JSONResponse({"error": "У файлі не знайдено пар термінів EN/UK"}, status_code=400)
    if mode == "merge":
        new_keys = {e.en.lower() for e in entries}
        entries = entries + [e for e in _custom_glossary_entries() if e.en.lower() not in new_keys]
    tmp = GLOSSARY_CUSTOM + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(glossary_mod.to_csv(entries))
    os.replace(tmp, GLOSSARY_CUSTOM)
    reload_glossary()
    return JSONResponse({"ok": True, "custom_terms": len(entries), "active_terms": len(GLOSSARY)})


@app.get("/admin/glossary/export")
def admin_glossary_export():
    return Response(
        content=glossary_mod.to_csv(_custom_glossary_entries()),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=glossary_custom.csv"},
    )


@app.post("/admin/glossary/clear")
def admin_glossary_clear():
    try:
        os.remove(GLOSSARY_CUSTOM)
    except FileNotFoundError:
        pass
    reload_glossary()
    return JSONResponse({"ok": True, "active_terms": len(GLOSSARY)})


@app.post("/admin/stats/clear")
def admin_stats_clear():
    clear_stats()
    return JSONResponse({"ok": True})



@app.get("/announcement")
def get_announcement():
    return JSONResponse(ANNOUNCEMENT.public(), headers={"Cache-Control": "no-store"})


@app.get("/admin/announcement")
def admin_get_announcement():
    return JSONResponse(ANNOUNCEMENT.get(), headers={"Cache-Control": "no-store"})


@app.post("/admin/announcement")
def admin_set_announcement(data: AnnouncementUpdate):
    try:
        saved = ANNOUNCEMENT.update(data)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        log.error(f"Announcement save failed: {exc}")
        return JSONResponse({"ok": False, "error": "Не вдалося зберегти"}, status_code=500)
    log.info("Announcement updated: enabled=%s level=%s", saved["enabled"], saved["level"])
    return JSONResponse({"ok": True, "announcement": saved, "public": ANNOUNCEMENT.public()})


@app.get("/health")
def health(deep: bool = False):
    """Liveness check for monitoring. ``?deep=1`` also checks the LLM server.

    Unauthenticated, so it reveals no addresses, model names or user data.
    """
    slots = _llm.stats()
    body = {"status": "ok", "version": APP_VERSION,
            "active_jobs": len(_active), "llm_waiting": slots["waiting"],
            "llm_busy": slots["busy"], "llm_slots": slots["slots"]}
    if not deep:
        return JSONResponse(body, headers={"Cache-Control": "no-store"})
    try:
        resp = _llm_get_tags(timeout=3)
        llm_ok = resp.status_code == 200
    except Exception:
        llm_ok = False
    body["llm"] = "ok" if llm_ok else "unreachable"
    if not llm_ok:
        body["status"] = "degraded"
    return JSONResponse(body, status_code=200 if llm_ok else 503,
                        headers={"Cache-Control": "no-store"})


@app.get("/languages")
def get_languages():
    langs = sorted(LANG_MAP.keys(), key=lambda k: LANG_NAMES_UK[k].lower())
    return JSONResponse([{"label": LANG_NAMES_UK[k], "value": k} for k in langs])


@app.get("/models")
def get_models():
    try:
        resp = _llm_get_tags(timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            models = [m["name"] for m in data.get("models", [])]
            return JSONResponse({"ok": True, "models": models, "current": CFG.get("model", "")})
        return JSONResponse({"ok": False, "models": [], "current": CFG.get("model", ""), "error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return JSONResponse({"ok": False, "models": [], "current": CFG.get("model", ""), "error": str(e)})


@app.get("/limits")
def get_limits():
    return JSONResponse({
        "max_chars":     CFG.get("max_chars",     30000),
        "max_pdf_pages": CFG.get("max_pdf_pages", 10),
        "max_upload_mb": _max_upload_mb(),
        "text_engine": "polyglot" if _polyglot_enabled() else "adapter",
        **_document_options(),
        "result_ttl_min": RESULT_TTL // 60,
    })


@app.get("/admin/gpu-history")
def admin_gpu_history(hours: int = 3):
    return JSONResponse({
        "hours": max(1, min(hours, 6)),
        "points": get_gpu_history(hours),
    })


def _public_config(cfg: dict) -> dict:
    return {k: v for k, v in cfg.items() if k not in SECRET_CONFIG_KEYS}


@app.get("/config")
def get_config():
    return JSONResponse(_public_config(CFG))


@app.get("/config/defaults")
def get_defaults():
    return JSONResponse(_public_config(DEFAULTS))


@app.post("/config")
def post_config(data: ConfigUpdate):
    global CFG
    updates = data.model_dump()
    updates["polyglot_model"] = data.polyglot_model.strip() or CFG.get("polyglot_model", "")
    CFG = {**CFG, **updates}
    try:
        save_config(CFG)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse({"ok": True})


@app.get("/jobs/{request_id}/progress")
def job_progress(request_id: str, request: Request):
    job = _active.get(request_id, _owner(request))
    headers = {"Cache-Control": "no-store"}
    if job is None:
        return JSONResponse({"error": "not found"}, status_code=404, headers=headers)
    data = job.progress()
    if getattr(job, "engine", None) == "polyglot":
        data.update(_gateway_job_state(request_id, _POLYGLOT_GATEWAY))
    elif _GATEWAY is not None and job.kind == KIND_TEXT and _text_engine() == "v2":
        data.update(_gateway_job_state(request_id))
    elif getattr(job, "engine", None) == "docutranslate":
        data.update(_gateway_job_state(request_id, _DOC_GATEWAY))
    elif _GATEWAY is not None:
        # built-in document engines: their calls wait at the gateway too
        data.update(_gateway_job_state(request_id))
    else:
        data.update(_llm.job_state(job))
    data.update(job.times(data.get("waited_ms")))
    if job.is_set():
        data["state"] = "stopped"
    return JSONResponse(data, headers=headers)


@app.post("/stop/{request_id}")
def stop_translation(request_id: str, request: Request):
    job = _active.get(request_id, _owner(request))
    if job is None or not _active.stop(request_id, _owner(request)):
        return JSONResponse({"error": "not found"}, status_code=404)
    if getattr(job, "engine", None) == "docutranslate":
        _gateway_cancel(request_id, _DOC_GATEWAY)
    elif getattr(job, "engine", None) == "polyglot":
        _gateway_cancel(request_id, _POLYGLOT_GATEWAY)
    elif _GATEWAY is not None:
        # text and v1 document jobs: drop their queued/running gateway calls
        _gateway_cancel(request_id)
    return JSONResponse({"ok": True})


# ── Text translation adapter v2 (Issue #6, docs/v2/adapters/TEXT.md) ────────
def _text_engine() -> str:
    """"v2" (text_adapter) or "legacy" (the v1 code path) for /translate.

    INTERPRES_TEXT_ENGINE overrides ``text_engine`` in translator_config.json;
    "legacy" is the rollback switch.
    """
    value = (os.environ.get("INTERPRES_TEXT_ENGINE")
             or str(CFG.get("text_engine") or "v2")).strip().lower()
    return "legacy" if value == "legacy" else "v2"


_GATEWAY_STATES = {"waiting": "waiting", "running": "running", "stopping": "running"}


def _gateway_cancel(request_id: str, link=None) -> None:
    """Cancel a job at the gateway in the background (idempotent)."""
    link = link or _GATEWAY
    if link is not None:
        threading.Thread(target=link.cancel, args=(request_id,),
                         name="gateway-cancel", daemon=True).start()


def _gateway_job_state(request_id: str, link=None) -> dict:
    link = link or _GATEWAY
    st = link.job_state(request_id) if link is not None else None
    state = _GATEWAY_STATES.get((st or {}).get("state"), "outside")
    waited = (st or {}).get("waited_ms")
    if state == "waiting":
        return {"state": "waiting", "ahead": max(1, st.get("ahead") or 1), "waited_ms": waited}
    if state == "running":
        return {"state": "running", "ahead": 0, "waited_ms": waited}
    return {"state": "outside", "ahead": None, "waited_ms": waited}


def _job_times(job, link=None) -> dict:
    """Times of a job for its own events, waiting as the gateway measured it."""
    link = link or _GATEWAY
    return job.times(_gateway_job_state(job.request_id, link)["waited_ms"]
                     if link is not None else None)


def _gateway_heartbeat(request_id: str):
    """Queue position for the SSE stream: an event when it changes."""
    last = {"ahead": None}

    def beat():
        st = _gateway_job_state(request_id)
        ahead = st["ahead"]
        if ahead is None or ahead == last["ahead"]:
            return None
        last["ahead"] = ahead
        return text_adapter.TextEvent("queue", ahead=ahead)
    return beat


@contextmanager
def _text_slot(stop_event):
    try:
        with _llm.slot(stop_event):
            yield
    except SchedulerStopped:
        raise text_adapter.Cancelled()


def _text_translator(stop_event, owner: str | None = None,
                     request_id: str | None = None) -> "text_adapter.TextTranslator":
    timeout = float(CFG.get("llm_timeout", 180))
    common = dict(temperature=float(CFG.get("temperature", 0.1)),
                  num_predict=int(CFG.get("max_tokens", 4096)),
                  read_timeout=timeout)
    if _GATEWAY is not None and request_id:
        client = text_adapter.OllamaChatClient(
            _GATEWAY.base_url, CFG["model"],
            headers=_GATEWAY.credentials(owner, request_id),
            queue_timeout=_GATEWAY.queue_timeout, **common)
        slot, heartbeat = None, _gateway_heartbeat(request_id)
    else:
        client = text_adapter.OllamaChatClient(CFG["base_url"], CFG["model"], **common)
        slot, heartbeat = (lambda: _text_slot(stop_event)), None
    settings = text_adapter.TranslatorSettings(
        max_chars=int(CFG.get("max_chars", 30000)),
        batch_chars=int(CFG.get("chunk_size", 3000)),
        retries=_retry_count(),
        custom_prompt=str(CFG.get("custom_prompt") or ""),
    )
    return text_adapter.TextTranslator(
        client, settings, glossary_hint=_glossary_hint,
        slot=slot, heartbeat=heartbeat,
    )


def _translate_v2(req: "TranslateRequest", request: Request):
    """/translate with the v2 text adapter; same SSE protocol as v1 plus
    ``progress`` and ``partial`` events.  Logs carry no text."""
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT)
    if rejected:
        return rejected
    client_ip = request.client.host if request.client else None

    def sse(data: dict) -> str:
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    owner = _owner(request)

    def generate():
        started = time.time()
        final_status = "error"
        final_error = None
        llm_ticket = None
        try:
            yield sse({"type": "id", "text": request_id})
            if _GATEWAY_CONFIGURED and _GATEWAY is None:
                final_error = "gateway_not_configured"
                yield sse({"type": "error", "text": "Переклад тексту тимчасово недоступний: "
                           "шлюз мовної моделі налаштовано неповністю. "
                           "Зверніться до адміністратора."})
                yield sse({"type": "done"})
                return
            translator = _text_translator(stop_event, owner, request_id)
            max_chars = translator.settings.max_chars
            if len(req.text) > max_chars:
                final_error = f"Text too long: {len(req.text)} > {max_chars}"
                yield sse({"type": "error", "text": f"Текст занадто довгий: "
                           f"{len(req.text)} символів (максимум {max_chars})"})
                yield sse({"type": "done"})
                return
            if not req.text.strip():
                final_error = "Empty text"
                yield sse({"type": "error", "text": "Введіть текст"})
                yield sse({"type": "done"})
                return

            if _GATEWAY is None:
                # Wait in the local LLM queue (shown to the user); each model
                # call inside the adapter also holds a scheduler slot.
                llm_ticket = _llm.request(stop_event)
                while not llm_ticket.wait(timeout=2):
                    if stop_event.is_set():
                        final_status = "stopped"
                        yield sse({"type": "done"})
                        return
                    ahead = _llm.position(stop_event)
                    if ahead > 0:
                        yield sse({"type": "queue", "ahead": ahead})
                yield sse({"type": "queue", "ahead": 0})
            # Gateway mode: no local ticket or slot; each model call waits in
            # the gateway's shared queue and the position comes as "queue"
            # events from the adapter's heartbeat.

            try:
                problem = _GATEWAY.problem() if _GATEWAY is not None else None
                if problem:
                    raise text_adapter.EngineUnavailable(
                        "Шлюз мовної моделі не підтвердив свою справжність, текст не надіслано. "
                        "Зверніться до адміністратора." if problem == "identity" else None)
                events = translator.translate(req.text, req.lang_from,
                                              req.lang_to, stop_event)
                with closing(events):
                    for event in events:
                        if event.type == "progress":
                            yield sse({"type": "progress", "done": event.done,
                                       "total": event.total})
                        elif event.type == "partial":
                            yield sse({"type": "partial", "text": event.text})
                        elif event.type == "queue":
                            yield sse({"type": "queue", "ahead": event.ahead,
                                       **_job_times(stop_event)})
                        elif event.type == "result":
                            final_status = "success"
                            yield sse({"type": "result", "text": event.text,
                                       "format": "text", "warnings": event.warnings,
                                       **_job_times(stop_event)})
            except text_adapter.Cancelled:
                final_status = "stopped"
            except text_adapter.TextAdapterError as e:
                final_error = e.code
                log.warning(f"Text translation failed: {e.code}")
                yield sse({"type": "error", "text": e.message})
            except Exception as e:
                final_error = type(e).__name__
                log.error(f"Text translation error: {type(e).__name__}\n"
                          f"{traceback.format_exc()}")
                yield sse({"type": "error",
                           "text": "Помилка сервера. Деталі в адмін-логах."})
            yield sse({"type": "done"})
        finally:
            if llm_ticket is not None:
                llm_ticket.close()
            if final_status != "success":
                # stop, disconnect or error: drop any call of this job still
                # queued or running at the gateway and refuse late retries
                _gateway_cancel(request_id)
            _active.finish(request_id)
            log_stat(
                ip=client_ip, kind="text", filename=None, file_ext=None,
                lang_from=req.lang_from, lang_to=req.lang_to,
                chars=len(req.text), pages=None,
                duration=round(time.time() - started, 2),
                status=final_status, error=final_error,
            )

    return JobStream(generate(), headers={"Cache-Control": "no-store"})


@app.post("/translate")
def translate(req: TranslateRequest, request: Request):
    if _text_engine() == "v2":
        return _translate_v2(req, request)
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT)
    if rejected:
        return rejected
    client_ip = request.client.host if request.client else None

    def generate():
        def log_event(msg: str):
            return f"data: {json.dumps({'type': 'log', 'text': msg})}\n\n"

        def ts():
            return datetime.datetime.now().strftime("%H:%M:%S")

        started = time.time()
        final_status = "error"
        final_error = None
        llm_ticket = None

        try:
            yield f"data: {json.dumps({'type': 'id', 'text': request_id})}\n\n"

            # Length check up front
            max_chars = CFG.get("max_chars", 30000)
            if len(req.text) > max_chars:
                final_error = "text_too_long"
                msg = (f"Текст занадто довгий: {len(req.text)} символів "
                       f"(максимум {max_chars})")
                yield log_event(f"[{ts()}] ERROR: {msg}")
                yield f"data: {json.dumps({'type': 'error', 'text': msg})}\n\n"
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                return

            # Wait in the shared LLM queue until our turn
            llm_ticket = _llm.request(stop_event)
            while not llm_ticket.wait(timeout=2):
                if stop_event.is_set():
                    final_status = "stopped"
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    return
                ahead = _llm.position(stop_event)
                if ahead > 0:
                    yield f"data: {json.dumps({'type': 'queue', 'ahead': ahead})}\n\n"

            yield f"data: {json.dumps({'type': 'queue', 'ahead': 0})}\n\n"

            normalized = req.text.replace("\r\n", "\n")

            yield log_event(f"[{ts()}] URL:   {CFG['base_url']}")
            yield log_event(f"[{ts()}] Model: {CFG['model']}")
            yield log_event(f"[{ts()}] Lang:  {req.lang_from} → {req.lang_to}")
            yield log_event(f"[{ts()}] Text:  {len(req.text)} chars")

            try:
                # Single LLM call with whole text — preserves cross-paragraph
                # context (terminology, document domain). The model keeps the
                # paragraph breaks naturally in its output.
                translated = _translate_plain_text(
                    normalized, req.lang_from, req.lang_to, stop_event,
                )
                if translated is None:
                    final_status = "stopped"
                    yield log_event(f"[{ts()}] Stopped by user")
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    return

                final_status = "success"
                yield log_event(f"[{ts()}] Done — {len(translated)} chars")
                yield f"data: {json.dumps({'type': 'token', 'text': translated})}\n\n"
                yield f"data: {json.dumps({'type': 'result', 'text': translated})}\n\n"

            except TranslationError as e:
                final_error = e.code
                log.warning(f"Translation failed: {e.code}")
                yield log_event(f"[{ts()}] ERROR: {e}")
                yield f"data: {json.dumps({'type': 'error', 'text': str(e)})}\n\n"
            except req_lib.exceptions.Timeout:
                final_error = "llm_timeout"
                log.error(f"Translation timeout after {CFG['llm_timeout']}s")
                yield log_event(f"[{ts()}] ERROR: Timeout after {CFG['llm_timeout']}s")
                yield f"data: {json.dumps({'type': 'error', 'text': error_codes.message('llm_timeout')})}\n\n"
            except Exception as e:
                final_error = error_codes.code_for_exception(e)
                log.error(f"Translation error {final_error}: {error_codes.describe(e)}")
                yield log_event(f"[{ts()}] ERROR: {final_error}")
                yield f"data: {json.dumps({'type': 'error', 'text': error_codes.message(final_error)})}\n\n"

            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        finally:
            if llm_ticket is not None:
                llm_ticket.close()
            _active.finish(request_id)
            log_stat(
                ip=client_ip,
                kind="text",
                filename=None,
                file_ext=None,
                lang_from=req.lang_from,
                lang_to=req.lang_to,
                chars=len(req.text),
                pages=None,
                duration=round(time.time() - started, 2),
                status=final_status,
                error=final_error,
            )

    return JobStream(generate())


# ── Polyglot: the text engine of 2.0 (docs/v2/adapters/POLYGLOT.md) ─────────
# Polyglot MCP as a library inside the internal Node.js service
# ``polyglot_service/``.  Every model call goes through the Ollama Gateway
# with a credential made here for each job; without a gateway it refuses.
_POLYGLOT_HEADERS = {"Cache-Control": "no-store"}


def _polyglot_enabled() -> bool:
    """INTERPRES_POLYGLOT overrides ``polyglot_enabled`` in
    translator_config.json.  Default: on wherever the gateway is set up; if
    the service does not answer, the page says so and nothing takes its place."""
    value = os.environ.get("INTERPRES_POLYGLOT", "").strip().lower()
    if value:
        return value in ("1", "true", "yes", "on")
    return CFG.get("polyglot_enabled", _GATEWAY_CONFIGURED) is True


def _load_polyglot():
    """(service client, gateway link); (None, None) if it cannot be used.

    With INTERPRES_GATEWAY_POLYGLOT_TOKEN(_FILE) the service gets a gateway
    token of its own, which may send only text; else Interpres-Atom's."""
    if _GATEWAY is None:
        return None, None
    token = os.environ.get("INTERPRES_GATEWAY_POLYGLOT_TOKEN", "")
    path = os.environ.get("INTERPRES_GATEWAY_POLYGLOT_TOKEN_FILE", "")
    try:
        if not token and path:
            with open(path, encoding="utf-8") as fh:
                token = fh.read().strip()
        link = (text_adapter.GatewayLink(_GATEWAY.base_url, token,
                                         queue_timeout=_GATEWAY.queue_timeout)
                if token or path else _GATEWAY)
        return polyglot_client.PolyglotService(
            os.environ.get("INTERPRES_POLYGLOT_URL", "http://127.0.0.1:8021")), link
    except (OSError, ValueError) as e:
        log.error("Polyglot is not configured correctly: %s", type(e).__name__)
        return None, None


_POLYGLOT, _POLYGLOT_GATEWAY = _load_polyglot()


_PolyglotTermText = Annotated[str, Field(
    min_length=1, max_length=polyglot_client.MAX_TERM_LEN,
    pattern=r"^[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f]*$")]


class PolyglotTerm(BaseModel):
    source: _PolyglotTermText
    target: _PolyglotTermText
    # other forms to look for: in the text and in the translation
    source_variants: list[_PolyglotTermText] = Field(default=[], max_length=10)
    target_variants: list[_PolyglotTermText] = Field(default=[], max_length=10)


class PolyglotRequest(BaseModel):
    text: str
    lang_from: str
    lang_to: str
    model: str = Field(min_length=1, max_length=256)
    # auto: prompt and parameters by model; polyglot: Polyglot unchanged (control)
    mode: Literal["auto", "polyglot"] = "auto"
    glossary: list[PolyglotTerm] = Field(default=[], max_length=100)
    use_shared_glossary: bool = True
    use_npp_glossary: bool = True


try:
    _NPP_TERMS = polyglot_glossary.load_npp()
except (OSError, KeyError, ValueError) as _e:
    log.error("NPP test glossary not loaded: %s", type(_e).__name__)
    _NPP_TERMS = []


def _polyglot_terms(req: "PolyglotRequest"):
    """(number of loaded terms, terms found in the text, entries for the service)."""
    lang_from, lang_to = LANG_MAP[req.lang_from], LANG_MAP[req.lang_to]
    own = [polyglot_glossary.Term(t.source.strip(), t.target.strip(),
                                  tuple(t.source_variants), tuple(t.target_variants))
           for t in req.glossary]
    npp = _NPP_TERMS if req.use_npp_glossary else []
    use_shared = req.use_shared_glossary and GLOSSARY_ENABLED
    shared = [polyglot_glossary.Term(e.en, e.uk, origin=polyglot_glossary.SHARED)
              for e in (GLOSSARY.entries if use_shared else [])]
    terms = polyglot_glossary.combine(own, npp, shared, lang_from, lang_to)
    found = polyglot_glossary.find(req.text, terms, lang_from)
    if req.mode == "polyglot":
        # as before model profiles: Polyglot looks for the terms itself
        old = GLOSSARY.find(req.text, req.lang_from, req.lang_to) if use_shared else []
        entries = polyglot_client.merge_glossary(
            [(t.source, t.target) for t in own],
            [(f.term.source, f.term.target) for f in found
             if f.term.origin == polyglot_glossary.NPP] + [(s, t) for s, t, _ in old])
    else:
        entries = [{"source": f.term.source, "target": f.term.target,
                    "forms": f.surfaces[:50]}
                   for f in found[:polyglot_client.MAX_TERMS]]
    return len(terms), found, entries


def _polyglot_result(req: "PolyglotRequest", event: dict) -> dict:
    """The text with the line boundaries of the source, and what to check.
    In the control mode the text stays exactly as Polyglot returned it."""
    lang_from, lang_to = LANG_MAP[req.lang_from], LANG_MAP[req.lang_to]
    warnings = polyglot_client.warnings_uk(event["warnings"])
    partial = polyglot_client.left_in_source(event["warnings"])
    try:
        # every known equivalent counts, also of a glossary that is switched off
        own = [polyglot_glossary.Term(t.source.strip(), t.target.strip(),
                                      tuple(t.source_variants), tuple(t.target_variants))
               for t in req.glossary]
        shared = [polyglot_glossary.Term(e.en, e.uk, origin=polyglot_glossary.SHARED)
                  for e in GLOSSARY.entries]
        reference = polyglot_glossary.combine(own, _NPP_TERMS, shared, lang_from, lang_to)
        if event.get("parts"):
            layout = polyglot_layout.restore(req.text, event["parts"], lang_from, lang_to, reference)
        else:
            layout = polyglot_layout.inspect(req.text, event["text"], lang_from, lang_to, reference)
        report = polyglot_checks.review(layout, lang_from, lang_to, reference)
    except Exception as e:          # a finished translation is not lost for a check
        log.error("Polyglot result not checked: %s", error_codes.describe(e))
        return {"text": event["text"], "status": "partial" if partial else "check",
                "warnings": warnings + ["Автоматичну перевірку не виконано: перевірте весь текст."],
                "checks": [], "structure": None, "completeness": "lost" if partial else "unconfirmed"}
    return {"text": layout.text, "status": "partial" if partial else
            "check" if warnings and report.status == "complete" else report.status,
            "completeness": "lost" if partial else report.completeness,
            "warnings": report.warnings + warnings, "checks": report.checks,
            "structure": {"source": layout.paragraphs, "model": layout.model_paragraphs,
                          "result": layout.result_paragraphs, "restored": layout.restored,
                          "lost": report.lost_lines}}


def _polyglot_in_prompt(found, entries, indexes) -> set:
    """Indexes into ``found`` of the terms the service put into a prompt."""
    sent = {entries[i]["source"].lower() for i in indexes}
    return {i for i, f in enumerate(found) if f.term.source.lower() in sent}


@app.get("/polyglot")
def polyglot_page():
    """Former address of the text page."""
    return RedirectResponse("/#text", status_code=307)


@app.get("/polyglot/info")
def polyglot_info():
    """What the page needs: languages, models of the gateway, limits."""
    if not _polyglot_enabled():
        return JSONResponse({"error": "not found"}, status_code=404)
    body = {"ok": False, "version": None, "languages": [], "models": [],
            "current": CFG.get("polyglot_model", ""), "max_chars": int(CFG.get("max_chars", 30000)),
            "shared_glossary": len(GLOSSARY) if GLOSSARY_ENABLED else 0,
            "npp_glossary": len(_NPP_TERMS), "error": None}
    try:
        if _POLYGLOT is None:
            raise polyglot_client.PolyglotError("gateway_not_configured")
        body["version"] = _POLYGLOT.version()
        codes = _POLYGLOT.languages()
        body["languages"] = [
            {"label": LANG_NAMES_UK[k], "value": k}
            for k in sorted(LANG_MAP, key=lambda k: LANG_NAMES_UK[k].lower())
            if LANG_MAP[k] in codes]
        resp = _llm_get_tags(timeout=5)
        if resp.status_code != 200:
            raise polyglot_client.PolyglotError("engine_unavailable")
        body["models"] = [m["name"] for m in resp.json().get("models", [])]
        body["ok"] = True
    except polyglot_client.PolyglotError as e:
        body["error"] = error_codes.message(e.code)
    except (req_lib.exceptions.RequestException, ValueError, KeyError, TypeError):
        body["error"] = error_codes.message("gateway_unreachable")
    return JSONResponse(body, headers=_POLYGLOT_HEADERS)


@app.post("/polyglot/translate")
def polyglot_translate(req: PolyglotRequest, request: Request):
    """SSE: id, queue, progress, delta, then result or error, then done.
    The words are Polyglot's own; only line boundaries are put back
    (``_polyglot_result``).  Logs carry no text."""
    if not _polyglot_enabled():
        return JSONResponse({"error": "not found"}, status_code=404)
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT)
    if rejected:
        return rejected
    stop_event.engine = "polyglot"
    owner = _owner(request)
    client_ip = request.client.host if request.client else None
    max_chars = int(CFG.get("max_chars", 30000))

    def sse(data: dict) -> str:
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    def problem() -> str | None:
        if _POLYGLOT is None:
            return "gateway_not_configured"
        if not req.text.strip():
            return "no_text"
        if len(req.text) > max_chars:
            return "text_too_long"
        if req.lang_from not in LANG_MAP or req.lang_to not in LANG_MAP:
            return "unsupported_language"
        if req.lang_from == req.lang_to:
            return "same_language"
        return None

    def generate():
        started = time.time()
        final_status, final_error = "error", None
        try:
            yield sse({"type": "id", "text": request_id})
            final_error = problem()
            if final_error:
                message = ("Введіть текст" if final_error == "no_text"
                           else error_codes.message(final_error))
                yield sse({"type": "error", "text": message})
                yield sse({"type": "done"})
                return
            loaded, found, entries = _polyglot_terms(req)
            events = _POLYGLOT.translate({
                "text": req.text, "model": req.model, "mode": req.mode,
                "from": LANG_MAP[req.lang_from], "to": LANG_MAP[req.lang_to],
                "glossary": entries,
            }, _POLYGLOT_GATEWAY.credentials(owner, request_id))
            try:
                with closing(events):
                    for event in events:
                        if stop_event.is_set():
                            raise polyglot_client.PolyglotCancelled()
                        kind = event.get("type")
                        if kind == "ping":
                            # every second, changed or not: a part that came
                            # and went between two pings also ends a wait
                            st = _gateway_job_state(request_id, _POLYGLOT_GATEWAY)
                            yield sse({"type": "queue", "ahead": st["ahead"] or 0,
                                       **stop_event.times(st["waited_ms"])})
                        elif kind == "chunk":
                            yield sse({"type": "progress", "done": event["done"],
                                       "total": event["total"]})
                        elif kind == "delta":
                            yield sse({"type": "delta", "text": event["text"]})
                        elif kind == "result":
                            final_status = "success"
                            result = _polyglot_result(req, event)
                            yield sse({
                                "type": "result", **result,
                                "terms": polyglot_glossary.report(
                                    loaded, found, _polyglot_in_prompt(
                                        found, entries, event["terms_in_prompt"]),
                                    result["text"], LANG_MAP[req.lang_to]),
                                **{k: event[k] for k in (
                                    "model", "chunks", "duration_ms", "queue_ms",
                                    "output_tokens", "eval_ms", "ctx_used", "num_ctx",
                                    "profile")}})
            except polyglot_client.PolyglotCancelled:
                final_status = "stopped"
            except polyglot_client.PolyglotError as e:
                final_error = e.code
                log.warning(f"Polyglot translation failed: {e.code}")
                yield sse({"type": "error", "text": error_codes.message(e.code)})
            except Exception as e:
                final_status, final_error = "error", "internal_error"
                log.error("Polyglot translation error: %s", error_codes.describe(e))
                yield sse({"type": "error", "text": error_codes.message(final_error)})
            yield sse({"type": "done"})
        finally:
            if final_status != "success":
                _gateway_cancel(request_id, _POLYGLOT_GATEWAY)
            _active.finish(request_id)
            log_stat(ip=client_ip, kind="polyglot", filename=None, file_ext=None,
                     lang_from=req.lang_from, lang_to=req.lang_to,
                     chars=len(req.text), pages=None,
                     duration=round(time.time() - started, 2),
                     status=final_status, error=final_error)

    return JobStream(generate(), headers=_POLYGLOT_HEADERS)


@app.post("/translate-html")
def translate_html(req: TranslateHtmlRequest, request: Request):
    """Translate HTML preserving formatting tags — text nodes only."""
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT)
    if rejected:
        return rejected
    client_ip = request.client.host if request.client else None

    def generate():
        def log_event(msg):
            return f"data: {json.dumps({'type': 'log', 'text': msg})}\n\n"
        def ts():
            return datetime.datetime.now().strftime("%H:%M:%S")

        started = time.time()
        final_status = "error"
        final_error = None
        llm_ticket = None

        try:
            yield f"data: {json.dumps({'type': 'id', 'text': request_id})}\n\n"

            max_chars = CFG.get("max_chars", 30000)
            if len(req.html) > max_chars:
                final_error = "text_too_long"
                msg = f"Текст занадто довгий: {len(req.html)} символів (максимум {max_chars})"
                yield f"data: {json.dumps({'type': 'error', 'text': msg})}\n\n"
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                return

            llm_ticket = _llm.request(stop_event)
            while not llm_ticket.wait(timeout=2):
                if stop_event.is_set():
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    return
                ahead = _llm.position(stop_event)
                if ahead > 0:
                    yield f"data: {json.dumps({'type': 'queue', 'ahead': ahead})}\n\n"

            yield f"data: {json.dumps({'type': 'queue', 'ahead': 0})}\n\n"
            yield log_event(f"[{ts()}] HTML translation: {len(req.html)} bytes")

            try:
                import html2text as h2t

                # Convert HTML → Markdown (like TipTap does in OpenWebUI)
                converter = h2t.HTML2Text()
                converter.ignore_links = False
                converter.body_width = 0  # no line wrapping
                markdown_text = converter.handle(req.html).strip()

                if not markdown_text:
                    final_status = "error"
                    yield f"data: {json.dumps({'type': 'error', 'text': 'Порожній текст'})}\n\n"
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    return

                yield log_event(f"[{ts()}] Markdown: {len(markdown_text)} chars")

                translated_md = ""
                if len([b for b in _PARA_SPLIT.split(markdown_text)[0::2] if b.strip()]) > 1:
                    # Several paragraphs: translate as paragraph batches so the
                    # blank lines between them survive (models tend to merge).
                    translated_md = _translate_plain_text(
                        markdown_text, req.lang_from, req.lang_to, stop_event,
                        markdown=True) or ""
                    if stop_event.is_set():
                        final_status = "stopped"
                        yield f"data: {json.dumps({'type': 'done'})}\n\n"
                        return
                    if translated_md:
                        yield f"data: {json.dumps({'type': 'token', 'text': translated_md})}\n\n"
                # One paragraph: stream it — model preserves ** ## - naturally
                for token in [] if translated_md else _translate_unit_streaming(
                    markdown_text, req.lang_from, req.lang_to, stop_event
                ):
                    if stop_event.is_set():
                        final_status = "stopped"
                        yield f"data: {json.dumps({'type': 'done'})}\n\n"
                        return
                    translated_md += token
                    yield f"data: {json.dumps({'type': 'token', 'text': token})}\n\n"

                translated_md = postprocess.postprocess(
                    markdown_text, translated_md, req.lang_to, markdown=True)
                if not translated_md:
                    final_status = "error"
                    yield f"data: {json.dumps({'type': 'error', 'text': 'Ollama не повернув результат'})}\n\n"
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    return

                final_status = "success"
                yield log_event(f"[{ts()}] Done — {len(translated_md)} chars")
                # Send Markdown — frontend renders it via marked.js (like OpenWebUI)
                yield f"data: {json.dumps({'type': 'result', 'text': translated_md, 'format': 'markdown'})}\n\n"

            except TranslationError as e:
                final_error = e.code
                log.warning(f"HTML translation failed: {e.code}")
                yield f"data: {json.dumps({'type': 'error', 'text': str(e)})}\n\n"
            except req_lib.exceptions.Timeout:
                final_error = "llm_timeout"
                yield f"data: {json.dumps({'type': 'error', 'text': error_codes.message('llm_timeout')})}\n\n"
            except Exception as e:
                final_error = error_codes.code_for_exception(e)
                log.error(f"HTML translation error {final_error}: {error_codes.describe(e)}")
                yield f"data: {json.dumps({'type': 'error', 'text': error_codes.message(final_error)})}\n\n"

            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        finally:
            if llm_ticket is not None:
                llm_ticket.close()
            _active.finish(request_id)
            log_stat(
                ip=client_ip, kind="text", filename=None, file_ext=None,
                lang_from=req.lang_from, lang_to=req.lang_to,
                chars=len(req.html), pages=None,
                duration=round(time.time() - started, 2),
                status=final_status, error=final_error,
            )

    return JobStream(generate())


async def _read_upload_limited(file: UploadFile, max_bytes: int) -> bytes | None:
    content = await file.read(max_bytes + 1)
    return None if len(content) > max_bytes else content


@app.post("/translate-file")
async def translate_file_endpoint(
    request: Request,
    file: UploadFile = File(...),
    lang_from: str = Form("auto"),
    lang_to: str = Form("Ukrainian"),
    use_glossary: bool = Form(True),        # DocuTranslate only
):
    filename = file.filename or "file.txt"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "txt"
    base = filename.rsplit(".", 1)[0] if "." in filename else filename
    client_ip = request.client.host if request.client else None
    max_upload_mb = _max_upload_mb()
    try:
        content = await _read_upload_limited(
            file,
            max_upload_mb * 1024 * 1024,
        )
    finally:
        await file.close()

    if content is None:
        message = f"Файл завеликий: максимальний розмір {max_upload_mb} MB"
        log_stat(
            ip=client_ip, kind="file", filename=filename, file_ext=ext,
            lang_from=lang_from, lang_to=lang_to, chars=None, pages=None,
            duration=0, status="error", error="file_too_large",
        )

        def reject_large_upload():
            yield f"data: {json.dumps({'type': 'error', 'text': message})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        return StreamingResponse(
            reject_large_upload(),
            media_type="text/event-stream",
            status_code=413,
        )

    owner = _owner(request)
    if _DOC_ADAPTER is None and ext in _DOC_REFUSED:
        # DocuTranslate was requested but is not usable: fail closed
        log_stat(ip=client_ip, kind="file", filename=filename, file_ext=ext,
                 lang_from=lang_from, lang_to=lang_to, chars=None, pages=None,
                 duration=0, status="error", error="doc_engine_not_configured")

        def refuse_doc_engine():
            text = ("Переклад документів цього формату тимчасово недоступний: сервіс "
                    "перекладу документів налаштовано неповністю. Зверніться до адміністратора.")
            yield f"data: {json.dumps({'type': 'error', 'text': text}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        return StreamingResponse(refuse_doc_engine(), media_type="text/event-stream",
                                 status_code=503)
    parse_lease, refusal = await _reserve_parsing(content, ext)
    if refusal is not None:
        status, code, text = refusal
        log_stat(ip=client_ip, kind="file", filename=filename, file_ext=ext,
                 lang_from=lang_from, lang_to=lang_to, chars=None, pages=None,
                 duration=0, status="error", error=code)
        return _refuse_file(status, text)
    try:
        if _doc_engine_for(ext) is not None:
            response = _translate_file_docutranslate(request, content, filename, ext, lang_from,
                                                     lang_to, owner, client_ip, parse_lease,
                                                     use_glossary)
        else:
            response = _translate_file_builtin(request, content, filename, base, ext, lang_from,
                                               lang_to, owner, client_ip, parse_lease)
    except BaseException:
        parse_lease.release()
        raise
    if not isinstance(response, JobStream):      # refused: too many jobs
        parse_lease.release()
    return response


def _refuse_file(status: int, text: str) -> StreamingResponse:
    body = (f"data: {json.dumps({'type': 'error', 'text': text}, ensure_ascii=False)}\n\n"
            f"data: {json.dumps({'type': 'done'})}\n\n")
    return StreamingResponse(iter([body]), media_type="text/event-stream", status_code=status,
                             headers={"Retry-After": "60"} if status == 503 else None)


async def _reserve_parsing(content: bytes, ext: str):
    """(lease, None), or (None, (HTTP status, code, message)) if the unpacked
    document does not fit into the memory for parsing."""
    try:
        if ext not in _OFFICE_FORMATS:
            return _parse_budget.acquire(), None
        package = await run_in_threadpool(ooxml_limits.inspect, content, _MAX_UNPACKED)
        need = ooxml_limits.working_memory(package, ext, _doc_engine_for(ext) is not None)
        if need > _parse_budget.max_bytes:
            raise ooxml_limits.TooLarge("parsed size")
        return _parse_budget.acquire(need), None
    except ooxml_limits.BadPackage:
        return None, (200, "file_unreadable", error_codes.message("file_unreadable"))
    except ooxml_limits.TooLarge:
        return None, (413, "file_too_large", "Після розпакування документ завеликий для "
                      "перекладу. Розділіть його на частини.")
    except BudgetExceeded:
        return None, (503, "server_busy", request_limits.MSG_BUSY)


def _translate_file_builtin(request: Request, content: bytes, filename: str, base: str,
                            ext: str, lang_from: str, lang_to: str, owner: str, client_ip,
                            parse_lease):
    request_id, stop_event, rejected = _start_job(request, KIND_FILE)
    if rejected:
        return rejected

    def generate():
        def ts():
            return datetime.datetime.now().strftime("%H:%M:%S")

        def log_event(msg: str):
            return f"data: {json.dumps({'type': 'log', 'text': f'[{ts()}] {msg}'})}\n\n"

        started = time.time()
        meta = {"chars": None, "pages": None}
        final_status = "error"
        final_error = None

        try:
            yield f"data: {json.dumps({'type': 'id', 'text': request_id})}\n\n"
            yield log_event(f"File: {filename} ({len(content)} bytes)")

            if ext == "docx":
                it = translate_docx_bytes(content, base, lang_from, lang_to, stop_event)
            elif ext == "pdf":
                it = translate_pdf_bytes(content, base, lang_from, lang_to, stop_event)
            elif ext == "pptx":
                it = translate_pptx_bytes(content, base, lang_from, lang_to, stop_event)
            elif ext == "xlsx":
                it = translate_xlsx_bytes(content, base, lang_from, lang_to, stop_event)
            else:
                it = translate_txt_bytes(content, base, lang_from, lang_to, stop_event)

            try:
                for event in it:
                    kind = event[0]
                    if kind == "log":
                        yield f"data: {json.dumps({'type': 'log', 'text': event[1]})}\n\n"
                    elif kind == "meta":
                        meta.update(event[1])
                    elif kind == "progress":
                        yield f"data: {json.dumps({'type': 'progress', 'text': event[1], 'pct': min(99, event[2])})}\n\n"
                    elif kind == "stats":
                        yield f"data: {json.dumps({'type': 'stats', 'tok_in': event[1], 'tok_out': event[2]})}\n\n"
                    elif kind == "error":
                        final_error = error_codes.safe_code(event[1])
                        text = event[2] if len(event) > 2 else error_codes.message(final_error)
                        log.warning(f"[{ext} file] error {final_error}")
                        yield f"data: {json.dumps({'type': 'error', 'text': text})}\n\n"
                        return
                    elif kind == "stopped":
                        final_status = "stopped"
                        yield f"data: {json.dumps({'type': 'log', 'text': 'Зупинено користувачем'})}\n\n"
                        yield f"data: {json.dumps({'type': 'done'})}\n\n"
                        return
                    elif kind == "done":
                        _, out_filename, mime, data = event
                        try:
                            file_id = _results.put(owner, out_filename, data, mime)
                        except ResultQuotaError:
                            final_error = "result_quota"
                            log.warning(f"[{ext} file] result quota exceeded "
                                        f"({len(data)} bytes)")
                            yield f"data: {json.dumps({'type': 'error', 'text': error_codes.message('result_quota')})}\n\n"
                            yield f"data: {json.dumps({'type': 'done'})}\n\n"
                            return
                        final_status = "success"
                        yield f"data: {json.dumps({'type': 'download', 'url': f'/download/{file_id}', 'filename': out_filename, 'result_id': file_id, 'status': 'unchecked', **_job_times(stop_event)})}\n\n"
                        # Generate HTML preview for DOCX files
                        if ext == "docx":
                            try:
                                import mammoth as _mammoth
                                html_val = sanitize_html(_mammoth.convert_to_html(io.BytesIO(data)).value)
                                if _results.set_preview(file_id, owner, html_val.encode("utf-8")):
                                    yield f"data: {json.dumps({'type': 'preview', 'url': f'/preview/{file_id}'})}\n\n"
                                else:
                                    yield f"data: {json.dumps({'type': 'log', 'text': 'Перегляд не створено: перевищено ліміт пам’яті для результатів'})}\n\n"
                            except ImportError:
                                yield f"data: {json.dumps({'type': 'log', 'text': 'Перегляд недоступний: встановіть mammoth (pip install mammoth)'})}\n\n"
                            except Exception as _e:
                                log.warning("mammoth preview failed: %s", type(_e).__name__)
                                yield f"data: {json.dumps({'type': 'log', 'text': 'Не вдалося створити перегляд'})}\n\n"
                        yield f"data: {json.dumps({'type': 'done'})}\n\n"
                        return
            except req_lib.exceptions.Timeout:
                final_error = "llm_timeout"
                log.error(f"[{ext} file] Timeout")
                yield log_event("ERROR: Timeout")
                yield f"data: {json.dumps({'type': 'error', 'text': error_codes.message('llm_timeout')})}\n\n"
                return
            except Exception as e:
                final_error = error_codes.code_for_exception(e)
                log.error(f"[{ext} file] error {final_error}: {error_codes.describe(e)}")
                yield log_event(f"ERROR: {final_error}")
                yield f"data: {json.dumps({'type': 'error', 'text': error_codes.message(final_error)})}\n\n"
                return

        finally:
            _active.finish(request_id)
            log_stat(
                ip=client_ip,
                kind="file",
                filename=filename,
                file_ext=ext,
                lang_from=lang_from,
                lang_to=lang_to,
                chars=meta.get("chars"),
                pages=meta.get("pages"),
                duration=round(time.time() - started, 2),
                status=final_status,
                error=final_error,
            )

    return JobStream(generate(), on_close=parse_lease.release, heavy=True)


_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


# ── Documents through DocuTranslate (Issues #4, #5, #7) ─────────────────────
# INTERPRES_DOC_ENGINE=docutranslate sends the formats of
# INTERPRES_DOCUTRANSLATE_FORMATS (default docx) to the DocuTranslate adapter
# instead of the built-in engine; every other format and the rollback
# (unset or "legacy") keep the v1 path.  The engine's model calls go through
# the Ollama Gateway with a per-job credential <token>:<owner>:<job>:file, so
# text and documents share one fair GPU queue; the local LLMScheduler is not
# used for these jobs.  Without the gateway the engine is not used at all.
# The browser talks only to Interpres-Atom: DocuTranslate and the gateway
# are internal services, their ids never reach the user.
_DOC_POLL = 1.0


_OFFICE_FORMATS = ("docx", "xlsx", "pptx")


def _load_doc_engine():
    """(adapter, gateway link, formats refused): fail closed.

    If DocuTranslate is requested but cannot be used (no gateway, unreadable
    token, bad settings, unknown INTERPRES_DOC_ENGINE value), its formats are
    refused with an error instead of silently going to the v1 engine."""
    engine = os.environ.get("INTERPRES_DOC_ENGINE", "").strip().lower()
    if engine in ("", "legacy"):
        return None, None, frozenset()
    raw = [f.strip().lower().lstrip(".") for f in os.environ.get(
        "INTERPRES_DOCUTRANSLATE_FORMATS", "docx").split(",") if f.strip()]
    wanted = frozenset(raw) if raw and set(raw) <= set(_OFFICE_FORMATS) \
        else frozenset(_OFFICE_FORMATS)
    if engine != "docutranslate":
        log.error("Unknown INTERPRES_DOC_ENGINE; documents refused (fail closed)")
        return None, None, frozenset(_OFFICE_FORMATS)
    if _GATEWAY is None:
        log.error("INTERPRES_DOC_ENGINE=docutranslate needs the Ollama Gateway "
                  "(INTERPRES_GATEWAY_URL and token); documents refused (fail closed)")
        return None, None, wanted
    from adapters.docutranslate import DocuTranslateAdapter, DocuTranslateConfig
    token = os.environ.get("INTERPRES_GATEWAY_DOC_TOKEN", "")
    path = os.environ.get("INTERPRES_GATEWAY_DOC_TOKEN_FILE", "")
    if not token and path:
        try:
            with open(path, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            log.error("Cannot read INTERPRES_GATEWAY_DOC_TOKEN_FILE; documents refused")
            return None, None, wanted
    try:
        link = (text_adapter.GatewayLink(_GATEWAY.base_url, token,
                                         queue_timeout=_GATEWAY.queue_timeout)
                if token else _GATEWAY)
        cfg = DocuTranslateConfig.from_mapping({
            "base_url": os.environ.get("INTERPRES_DOCUTRANSLATE_URL", "http://127.0.0.1:8010"),
            # the address DocuTranslate itself uses to reach the gateway
            "llm_base_url": os.environ.get("INTERPRES_DOCUTRANSLATE_LLM_URL")
                            or link.base_url + "/v1",
            "model": CFG["model"],              # every job gets the current one, see below
            "formats": raw,
            "max_upload_bytes": int(CFG.get("max_upload_mb", 50)) * 1024 * 1024,
            "max_active_jobs": _env_int("INTERPRES_DOCUTRANSLATE_MAX_JOBS", 4, minimum=1),
            "result_ttl": float(os.environ.get("INTERPRES_DOCUTRANSLATE_RESULT_TTL", "300")),
        })
        text_adapter.openai_base(cfg.llm_base_url)      # must look like .../v1
    except (ValueError, TypeError) as e:
        log.error(f"DocuTranslate settings invalid ({type(e).__name__}); documents refused")
        return None, None, wanted
    log.info(f"Documents ({', '.join(cfg.formats)}) use DocuTranslate through the gateway")
    # The LLM address may be set by hand (DocuTranslate on another LXC/VM can
    # know the gateway under another name).  Before every job it must prove to
    # be this gateway, so a mistyped address (Ollama itself, another gateway)
    # cannot bypass the shared queue.
    adapter = DocuTranslateAdapter(cfg, llm_check=lambda: link.leads_here(cfg.llm_base_url))
    return adapter, link, frozenset()


_DOC_ADAPTER, _DOC_GATEWAY, _DOC_REFUSED = _load_doc_engine()


def _doc_engine_for(ext: str):
    if _DOC_ADAPTER is not None and ext in _DOC_ADAPTER.cfg.formats:
        return _DOC_ADAPTER
    return None


# DocuTranslate looks for a term anywhere in the text, also inside other words:
# "NDE" is in "under" and "independent".  The full term stays in the list.
_DOC_GLOSSARY_SKIP = frozenset(("nde",))


def _doc_glossary_enabled() -> bool:
    return GLOSSARY_ENABLED and os.environ.get("INTERPRES_DOCUTRANSLATE_GLOSSARY", "1") != "0"


def _document_options() -> dict:
    """What the page can offer for documents with the current settings."""
    formats = [f for f in ("docx", "xlsx", "pptx", "pdf", "txt") if f not in _DOC_REFUSED]
    return {
        "formats": formats,
        # where the user can switch the glossary off
        "glossary_formats": [f for f in formats if _doc_engine_for(f) is not None] if _doc_glossary_enabled() else [],
    }


def _doc_glossary(lang_from: str, lang_to: str) -> dict:
    """Terms for DocuTranslate's own glossary (``glossary_dict``), which puts
    those that occur in a chunk into its prompt.  Entries of the administrator
    win over the NPP list and the built-in ones.  Off: INTERPRES_GLOSSARY=0 or,
    for documents only, INTERPRES_DOCUTRANSLATE_GLOSSARY=0."""
    if not _doc_glossary_enabled():
        return {}
    dst = LANG_MAP.get(lang_to, "")
    src = LANG_MAP.get(lang_from) or {"uk": "en", "en": "uk"}.get(dst, "")
    if (src, dst) not in (("en", "uk"), ("uk", "en")):
        return {}
    custom = [polyglot_glossary.Term(e.en, e.uk) for e in _custom_glossary_entries()]
    if src == "uk":
        custom = [t.reversed() for t in custom]
    shared = [polyglot_glossary.Term(e.en, e.uk, origin=polyglot_glossary.SHARED)
              for e in GLOSSARY.entries]
    terms: dict[str, str] = {}
    for t in polyglot_glossary.combine(custom, _NPP_TERMS, shared, src, dst):
        for source in (t.source, *t.source_variants):
            if source.lower() not in _DOC_GLOSSARY_SKIP:
                terms.setdefault(source.lower(), t.target)
    return terms


def _doc_sweeper() -> None:
    while True:
        time.sleep(30)
        try:
            _DOC_ADAPTER.sweep()
        except Exception as e:  # never let the sweeper die
            log.warning(f"DocuTranslate sweep error: {type(e).__name__}")


if _DOC_ADAPTER is not None:
    threading.Thread(target=_doc_sweeper, name="doc-sweeper", daemon=True).start()


@app.on_event("shutdown")
def _release_doc_jobs() -> None:
    if _DOC_ADAPTER is not None:
        _DOC_ADAPTER.release_all()


def _docx_preview(file_id: str, owner: str, data: bytes):
    """Sanitised HTML preview within the result quotas, or None."""
    try:
        import mammoth as _mammoth
        html_val = sanitize_html(_mammoth.convert_to_html(io.BytesIO(data)).value)
    except Exception as e:
        log.warning(f"mammoth preview failed: {type(e).__name__}")
        return None
    if not _results.set_preview(file_id, owner, html_val.encode("utf-8")):
        return None                       # over the RAM quota: download only
    return f"/preview/{file_id}"


def _translate_file_docutranslate(request: Request, content: bytes, filename: str,
                                  ext: str, lang_from: str, lang_to: str,
                                  owner: str, client_ip, parse_lease,
                                  use_glossary: bool = True):
    from adapters.base import AdapterError, JobState

    adapter, link = _DOC_ADAPTER, _DOC_GATEWAY
    request_id, job, rejected = _start_job(request, KIND_FILE)
    if rejected:
        return rejected
    job.engine = "docutranslate"

    def sse(data: dict) -> str:
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    state = {"status": "error", "error": None, "job_id": None, "content": content,
             "finished": False}
    del content

    def run():
        st_ = state
        yield sse({"type": "id", "text": request_id})
        yield sse({"type": "progress", "text": "Надсилаю документ на переклад", "pct": 0})
        try:
            st_["job_id"] = adapter.start(
                st_["content"], filename,
                {"to_lang": lang_to, "from_lang": lang_from,
                 "glossary": _doc_glossary(lang_from, lang_to) if use_glossary else {}},
                llm_api_key=link.api_key(owner, request_id, KIND_FILE),
                # as set in the admin panel now; a running job keeps its own
                model=CFG["model"])
        except AdapterError as e:
            st_["error"] = e.code
            yield sse({"type": "error", "text": e.message})
            return
        finally:
            st_["content"] = b""                   # the upload is no longer needed
        job_id = st_["job_id"]
        job.begin_progress(100, "percent")
        shown, failures = None, 0
        while True:
            if job.is_set():
                st_["status"] = "stopped"
                yield sse({"type": "log", "text": "Зупинено користувачем"})
                return
            try:
                st = adapter.status(job_id)
                failures = 0
            except AdapterError as e:
                failures += 1
                if failures >= 5:
                    st_["error"] = e.code
                    yield sse({"type": "error", "text": e.message})
                    return
                job.wait(_DOC_POLL)
                continue
            if st.state == JobState.SUCCEEDED:
                break
            if st.state == JobState.FAILED:
                st_["error"] = "engine_failed"
                yield sse({"type": "error", "text": st.error or
                           "Сервіс не зміг перекласти документ."})
                return
            if st.state == JobState.CANCELLED:
                st_["status"] = "stopped"
                return
            pct = min(99, st.progress or 0)
            gw = _gateway_job_state(request_id, link)
            if gw["state"] == "waiting":
                label = f"Черга GPU: попереду {gw['ahead']}"
            elif st.state == JobState.QUEUED:
                label = "Очікує в сервісі перекладу"
            else:
                label = "Переклад документа"
            job.set_completed(pct)
            if (label, pct) != shown:
                shown = (label, pct)
                yield sse({"type": "progress", "text": label, "pct": pct})
            job.wait(_DOC_POLL)

        try:
            res = adapter.result(job_id)
        except AdapterError as e:
            st_["error"] = e.code
            yield sse({"type": "error", "text": e.message})
            return
        try:
            file_id = _results.put(owner, res.filename, res.data, res.mime)
        except ResultQuotaError:
            st_["error"] = "result_quota"
            yield sse({"type": "error", "text": error_codes.message("result_quota")})
            return
        # a document with lost or changed content is given out, but not as a success
        st_["finished"] = True
        if res.status == "partial":
            st_["error"] = "doc_needs_review"
        else:
            st_["status"] = "success"
        yield sse({"type": "download", "url": f"/download/{file_id}",
                   "filename": res.filename, "result_id": file_id, "status": res.status,
                   **_job_times(job, link)})
        for text in res.warnings:              # shown to the owner, not logged
            yield sse({"type": "log", "text": text, "level": res.status})
        if ext == "docx":
            url = _docx_preview(file_id, owner, res.data)
            if url:
                yield sse({"type": "preview", "url": url})

    def generate():
        started = time.time()
        try:
            try:
                yield from run()
            except Exception as e:
                state["error"] = type(e).__name__
                log.error(f"DocuTranslate job error: {type(e).__name__}")
                yield sse({"type": "error", "text": "Помилка сервера. Деталі в адмін-логах."})
            yield sse({"type": "done"})
        finally:
            # also on stop and on browser disconnect (GeneratorExit)
            state["content"] = b""
            job_id = state["job_id"]
            if job_id is not None:
                if not state["finished"]:
                    adapter.cancel(job_id)
                # the engine deletes its temporary files on release; if it
                # does not confirm, the sweeper retries
                adapter.release(job_id)
            if not state["finished"]:
                _gateway_cancel(request_id, link)
            _active.finish(request_id)
            log_stat(ip=client_ip, kind="file", filename=filename, file_ext=ext,
                     lang_from=lang_from, lang_to=lang_to, chars=None, pages=None,
                     duration=round(time.time() - started, 2),
                     status=state["status"], error=state["error"])

    return JobStream(generate(), on_close=parse_lease.release, heavy=True,
                     headers={"Cache-Control": "no-store"})


@app.get("/download/{file_id}")
def download_file(file_id: str, request: Request):
    entry = _results.get(file_id, _owner(request))
    if not entry:
        return JSONResponse({"error": "not found"}, status_code=404)
    return Response(
        content=entry.data,
        media_type=entry.mime,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(entry.filename)}",
            **_NO_STORE,
        },
    )


@app.post("/results/release")
async def release_results(request: Request):
    """Drop the caller's own results from memory (called by the UI)."""
    try:
        data = json.loads(await request.body() or b"{}")
        ids = data.get("ids", []) if isinstance(data, dict) else []
    except (ValueError, UnicodeDecodeError):
        ids = []
    if not isinstance(ids, list):
        ids = []
    removed = _results.release(ids[:100], _owner(request))
    return JSONResponse({"released": removed})


@app.get("/preview/{file_id}")
def preview_file(file_id: str, request: Request):
    entry = _results.get(file_id, _owner(request))
    html = entry.preview_html if entry else None
    if not html:
        return JSONResponse({"error": "not found"}, status_code=404)
    # Wrap in a minimal page with basic typography.  The body was sanitised
    # when stored; sanitise again so nothing unsafe is ever served.
    wrapped = (
        "<!DOCTYPE html><html><head><meta charset='UTF-8'>"
        "<style>body{font-family:sans-serif;max-width:860px;margin:40px auto;"
        "padding:0 24px;line-height:1.6;color:#222;}"
        "table{border-collapse:collapse;width:100%}"
        "td,th{border:1px solid #ccc;padding:6px 10px}"
        "img{max-width:100%}</style></head><body>"
        + sanitize_html(html.decode("utf-8"))
        + "</body></html>"
    )
    return Response(content=wrapped, media_type="text/html; charset=utf-8",
                    headers={**_NO_STORE,
                             "Content-Security-Policy": PREVIEW_CSP,
                             "X-Content-Type-Options": "nosniff",
                             "Referrer-Policy": "no-referrer",
                             "Cross-Origin-Resource-Policy": "same-origin"})


@app.post("/heartbeat")
def heartbeat(data: dict, request: Request):
    sid = data.get("sid", "")
    if not isinstance(sid, str) or not 1 <= len(sid) <= 128:
        return JSONResponse({"online": 0}, status_code=400)
    now = time.time()
    client_ip = request.client.host if request.client else "unknown"
    with _sessions_lock:
        _sessions[sid] = (now, client_ip)
    return JSONResponse({"online": _online_session_count(now)})


@app.post("/heartbeat-leave")
async def heartbeat_leave(request: Request):
    try:
        data = await request.json()
        with _sessions_lock:
            _sessions.pop(data.get("sid", ""), None)
    except Exception:
        pass
    return JSONResponse({"ok": True})


def _set_admin_password_cli() -> int:
    import getpass
    pwd = getpass.getpass("Новий пароль адміністратора: ")
    if len(pwd) < 10:
        print("Пароль має містити щонайменше 10 символів.")
        return 1
    if getpass.getpass("Повторіть пароль: ") != pwd:
        print("Паролі не збігаються.")
        return 1
    cfg = load_config()
    cfg["auth_pass_hash"] = hash_password(pwd)
    cfg.pop("auth_pass", None)
    save_config(cfg)
    print(f"Пароль збережено як хеш у {CONFIG_FILE}. Перезапустіть сервіс.")
    return 0


_MB = 1024 * 1024


def _body_limit_for(path: str):
    """(max body bytes, answer as SSE, message) for a request path."""
    if path == "/translate-file":
        mb = _max_upload_mb()
        return mb * _MB + _FORM_OVERHEAD, True, f"Файл завеликий: максимальний розмір {mb} MB"
    if path == "/admin/glossary":
        return 5 * _MB + 64 * 1024, False, "Файл глосарію завеликий (максимум 5 MB)"
    limit = max(2 * _MB, int(CFG.get("max_chars", 30000)) * 6 + 64 * 1024)
    sse = path in ("/translate", "/translate-html", "/polyglot/translate")
    return limit, sse, "Запит завеликий"


# Outermost middleware: reject oversized bodies before anything parses them.
app.add_middleware(request_limits.BodySizeLimitMiddleware, limit_for=_body_limit_for,
                   budget=_input_budget, counted=_UPLOAD_PATHS.__contains__,
                   body_timeout=UPLOAD_TIMEOUT)


if __name__ == "__main__":
    import sys
    if "--set-admin-password" in sys.argv[1:]:
        sys.exit(_set_admin_password_cli())
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)
