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
from concurrent.futures import ThreadPoolExecutor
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
from fastapi import FastAPI, UploadFile, File, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from admin_auth import (
    LoginThrottle, admin_password_configured, check_credentials, hash_password,
    same_origin,
)
import admin_backup
import admin_log
import settings_file
import usage_stats
from announcement import AnnouncementConflict, AnnouncementStore, AnnouncementUpdate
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
    "model":           "rinex20/translategemma3:12b",         # documents (DocuTranslate)
    "builtin_model":   "rinex20/translategemma3:12b",         # PDF, TXT (built-in engine)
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
    "builtin_max_chars":     30000,
    "builtin_max_upload_mb": 50,
    "max_jobs_per_ip": 0,          # 0: no limit, several people may share an address
    "maintenance":     False,      # new translations are refused, running ones finish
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



# One value was used for every engine before; where the built-in one has no
# value of its own yet, it keeps the shared one.
_BUILTIN_FROM = {"builtin_model": "model", "builtin_max_chars": "max_chars",
                 "builtin_max_upload_mb": "max_upload_mb"}


def _with_builtin(settings: dict) -> dict:
    """Settings from an older version, copy or script: nothing changes for users."""
    return {**{new: settings[old] for new, old in _BUILTIN_FROM.items() if old in settings},
            **settings}


SETTINGS_PROBLEM = None       # "previous" or "lost", see settings_file.load
_config_lock = threading.RLock()


def load_config() -> dict:
    global SETTINGS_PROBLEM
    data, SETTINGS_PROBLEM = settings_file.load(CONFIG_FILE)
    if SETTINGS_PROBLEM:
        log.error("The settings file %s is damaged or not readable; %s", CONFIG_FILE,
                  "the previous version is used" if SETTINGS_PROBLEM == "previous"
                  else "default settings are used")
    return {**DEFAULTS, **_with_builtin(data)}


def save_config(cfg: dict) -> None:
    settings_file.save(CONFIG_FILE, cfg)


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


_glossary_lock = threading.Lock()


def _save_glossary(entries) -> None:
    tmp = GLOSSARY_CUSTOM + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(glossary_mod.to_csv(entries))
    os.replace(tmp, GLOSSARY_CUSTOM)
    reload_glossary()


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


# Detailed records are kept for the retention period, which the summaries by
# period and by IP need; this many are the limit for the size of the database.
_STATS_KEEP = 50000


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
        usage_stats.migrate(conn)
        admin_log.init(conn)
        conn.commit()
    if scrubbed:
        with _stats_conn() as conn:
            conn.execute("VACUUM")
        log.info(f"Removed file names from {scrubbed} stats record(s)")


def _fold_stats(conn, where: str, params: tuple) -> int:
    """Add the chosen records to the totals, then delete them."""
    conn.execute(f"""
        UPDATE stats_totals SET
            total = total + s.n, success = success + s.ok, errors = errors + s.bad,
            stopped = stopped + s.halted, total_chars = total_chars + s.chars,
            total_seconds = total_seconds + s.seconds, total_pages = total_pages + s.pages
        FROM (SELECT COUNT(*) AS n, COALESCE(SUM(status = 'success'), 0) AS ok,
                     COALESCE(SUM(status = 'error'), 0) AS bad,
                     COALESCE(SUM(status = 'stopped'), 0) AS halted,
                     COALESCE(SUM(chars), 0) AS chars, COALESCE(SUM(duration), 0) AS seconds,
                     COALESCE(SUM(pages), 0) AS pages FROM stats WHERE {where}) AS s
        WHERE id = 1
    """, params)
    return conn.execute(f"DELETE FROM stats WHERE {where}", params).rowcount or 0


def _rotate_stats(conn):
    """Only the newest _STATS_KEEP records stay detailed."""
    _fold_stats(conn, "id <= (SELECT id FROM stats ORDER BY id DESC LIMIT 1 OFFSET ?)", (_STATS_KEEP,))


def _sanitize_stat_error(error, filename: str | None = None) -> str | None:
    """Reduce an error to an allowlisted code: free text is never stored."""
    if not error:
        return None
    if isinstance(error, BaseException):
        return error_codes.code_for_exception(error)
    return error_codes.safe_code(error)


_FILE_FORMATS = ("docx", "xlsx", "pptx", "pdf", "txt")


def log_stat(**kwargs):
    """Record technical statistics only: never file names or document text."""
    fields = ["timestamp", "ip", "kind", "filename", "file_ext",
              "lang_from", "lang_to", "chars", "pages", "duration",
              "status", "error", "waited_ms", "size_bytes"]
    # these come from the request: the end of a file name is not a format
    if kwargs.get("file_ext") not in (None, *_FILE_FORMATS):
        kwargs["file_ext"] = "інший"
    for name in ("lang_from", "lang_to"):
        if kwargs.get(name) not in (None, "auto", *LANG_MAP):
            kwargs[name] = None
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
    period; only the totals keep their numbers."""
    try:
        days = int(CFG.get("stats_retention_days", 30) if days is None else days)
    except (TypeError, ValueError):
        days = 30
    if days <= 0:
        return 0
    cutoff = datetime.datetime.fromtimestamp((now or time.time()) - days * 86400)
    cutoff_str = cutoff.isoformat(timespec="seconds")
    with _stats_lock, _stats_conn() as conn:
        deleted = _fold_stats(conn, "timestamp < ?", (cutoff_str,))
        conn.commit()
        return deleted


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


def _journal(action: str, ip: str | None = None, **details) -> None:
    """A journal that cannot be written must not stop the administrator."""
    try:
        with _stats_lock, _stats_conn() as conn:
            admin_log.add(conn, action, ip, details)
            conn.commit()
    except Exception as e:
        log.error("Admin journal failed: %s", type(e).__name__)


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


if SETTINGS_PROBLEM:
    _journal("settings_recovered", version=SETTINGS_PROBLEM)

# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI()


ADMIN_PATHS = ("/admin", "/config")
ADMIN_ENV_PASSWORD = os.environ.get("INTERPRES_ADMIN_PASSWORD") or None
# Fields that never leave the server through /config.
SECRET_CONFIG_KEYS = settings_file.SECRET_KEYS
_login_throttle = LoginThrottle()

ADMIN_NOT_CONFIGURED_HTML = """<!doctype html><html lang="uk"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>:root{color-scheme:light dark} pre{background:#8883;overflow-x:auto}</style>
<title>Interpres-Atom — пароль не задано</title>
<body style="font-family:sans-serif;max-width:640px;margin:40px auto;line-height:1.5">
<h2>Пароль адміністратора не задано</h2>
<p>Адмін-панель вимкнена, доки не задано власний пароль. Стандартний пароль більше не приймається.</p>
<p>Docker Compose, у каталозі <code>deploy/stack</code>:</p>
<pre style="padding:12px">docker compose run --rm interpres-atom --set-admin-password
docker compose restart interpres-atom</pre>
<p>Встановлення без Docker, від root:</p>
<pre style="padding:12px">cd /opt/interpres-atom
runuser -u interpres -- .venv/bin/python translate_server.py --set-admin-password
systemctl restart interpres-atom</pre>
<p>Або задайте змінну середовища <code>INTERPRES_ADMIN_PASSWORD</code> для сервісу.</p>
</body></html>"""


# a damaged file must not look like a password that was never set
ADMIN_SETTINGS_LOST_HTML = ADMIN_NOT_CONFIGURED_HTML.replace(
    "<h2>Пароль адміністратора не задано</h2>",
    "<h2>Файл налаштувань пошкоджено</h2>\n<p>Файл налаштувань не вдалося прочитати, попередньої "
    "версії немає. Діють типові налаштування. Пошкоджений файл збережеться поруч із закінченням "
    "<code>.damaged</code>, щойно ви задасте пароль.</p>")


def _admin_page(title: str, text: str) -> str:
    return f"""<!doctype html><html lang="uk"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>:root{{color-scheme:light dark}}</style>
<title>Interpres-Atom — {title}</title>
<body style="font-family:sans-serif;max-width:640px;margin:40px auto;padding:0 16px;line-height:1.5">
<h2>{title}</h2>
<p>{text}</p>
<p><a href="/admin">Увійти</a> · <a href="/">До перекладача</a></p>
</body></html>"""


def _login_blocked(wait: int) -> Response:
    minutes = -(-wait // 60)
    text = (f"З вашої адреси було {_login_throttle.max_failures} невдалих спроб входу. Спробуйте "
            f"знову через {minutes} хв. Переклад працює, як звичайно.")
    return HTMLResponse(_admin_page("Вхід тимчасово заблоковано", text), status_code=429,
                        headers={"Retry-After": str(wait), "Cache-Control": "no-store"})


def _login_needed(request: Request) -> Response:
    headers = {"Cache-Control": "no-store"}
    # A script of an open page gets no challenge: the browser would ask for the
    # password out of the blue, again with every look at the state.
    if not request.headers.get("X-Requested-With"):
        headers["WWW-Authenticate"] = 'Basic realm="Translator Admin", charset="UTF-8"'
    return HTMLResponse(_admin_page("Потрібен пароль адміністратора",
                                    "Адміністрування відкривається після входу."),
                        status_code=401, headers=headers)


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
        return HTMLResponse(ADMIN_SETTINGS_LOST_HTML if SETTINGS_PROBLEM == "lost"
                            else ADMIN_NOT_CONFIGURED_HTML, status_code=503)

    client_ip = _ip(request)
    wait = _login_throttle.retry_after(client_ip)
    if wait:
        return _login_blocked(wait)

    auth = request.headers.get("Authorization", "")
    authorized, guess = False, None
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8")
            guess = _login_throttle.guess(decoded, CFG)
            if _login_throttle.failed_before(client_ip, guess):
                return _login_needed(request)
            user, _, pwd = decoded.partition(":")
            authorized = check_credentials(user, pwd, CFG, ADMIN_ENV_PASSWORD)
        except Exception:
            authorized = False
        if not authorized:
            _login_throttle.failure(client_ip, guess)
            log.warning("Admin login failed from %s", client_ip)
            _journal("login_blocked" if _login_throttle.retry_after(client_ip) else "login_failed",
                     client_ip)
    if not authorized:
        return _login_needed(request)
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


def _finish_job(request_id: str, job: Job, link=None, **stat) -> None:
    """The job is over: its place is free, its numbers go to the statistics."""
    _active.finish(request_id)
    if job.is_set() and stat["status"] == "error" and stat["error"] != "doc_needs_review":
        stat.update(status="stopped", error=None)      # its broken call is no failure
    log_stat(waited_ms=_job_times(job, link)["waited_ms"], **stat)


MSG_MAINTENANCE = ("Технічні роботи: нові переклади тимчасово не приймаються. "
                   "Спробуйте трохи пізніше.")
_MSG_CANCELLED = "Переклад скасував адміністратор."


def _with_reason(job: Job, events):
    """Events of a job; if the administrator cancels it, its owner is told so."""
    def told() -> str:
        return f"data: {json.dumps({'type': 'error', 'text': _MSG_CANCELLED})}\n\n"

    answered = False
    with closing(events):
        for event in events:
            kind = event[:30].partition('"type": "')[2].partition('"')[0]
            if kind == "error":
                answered = True
                if job.by_admin:
                    event = told()
            elif kind in ("result", "download"):
                answered = True
            elif kind == "done" and job.by_admin and not answered:
                yield told()
            yield event


def _start_job(request: Request, kind: str, **about):
    """Register a job, or build an SSE 429 response if limits are reached."""
    if CFG.get("maintenance"):
        return None, None, _refuse(503, MSG_MAINTENANCE)
    try:
        request_id, job = _active.start(_owner(request), kind, ip=_ip(request),
                                        max_per_ip=int(CFG.get("max_jobs_per_ip") or 0), **about)
    except JobLimitError as e:
        return None, None, _refuse(429, str(e))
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
_UPLOAD_PATHS = frozenset({"/translate-file", "/admin/glossary", "/admin/restore"})


def _max_upload_mb(ext: str) -> int:
    """The admin's file limit for the engine of this format, never above the
    quota for all uploads."""
    name = "builtin_max_upload_mb" if _doc_engine_for(ext) is None else "max_upload_mb"
    return min(int(CFG.get(name, 50)), INPUT_MAX_MB)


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


GPU_HISTORY_HOURS = 12      # a working day and more; the records are kept for 24


def get_gpu_history(hours: int = 3) -> list[dict]:
    hours = max(1, min(int(hours), GPU_HISTORY_HOURS))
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
        payload={"model": CFG["builtin_model"], "stream": True, "max_tokens": CFG["max_tokens"],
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
                    "model": CFG["builtin_model"],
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
                    "model": CFG["builtin_model"],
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
                    "model": CFG["builtin_model"],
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

    max_chars = CFG.get("builtin_max_chars", 30000)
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

    max_chars = CFG.get("builtin_max_chars", 30000)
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

    max_chars = CFG.get("builtin_max_chars", 30000)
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

    max_chars = CFG.get("builtin_max_chars", 30000)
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
    builtin_model: str = Field(default=DEFAULTS["builtin_model"], min_length=1, max_length=256)
    builtin_max_chars: int = Field(default=DEFAULTS["builtin_max_chars"], ge=1000, le=1000000)
    builtin_max_upload_mb: int = Field(default=DEFAULTS["builtin_max_upload_mb"], ge=1, le=500)
    max_jobs_per_ip: int = Field(default=DEFAULTS["max_jobs_per_ip"], ge=0, le=100)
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
                           "text.js", "documents.js", "admin.css", "admin.js"))
# a page can load and call nothing but this server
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
    """Scripts and styles of the pages; they need no internet access and hold
    no secrets, so those of the admin panel are served without the password."""
    if name not in _STATIC_FILES:
        return JSONResponse({"error": "not found"}, status_code=404)
    with open(os.path.join(STATIC_DIR, name), "rb") as fh:
        data = fh.read()
    # asked for on every load: after an update nobody keeps an old script
    return Response(content=data, media_type=_STATIC_TYPES[os.path.splitext(name)[1]],
                    headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


def _page(name: str) -> HTMLResponse:
    with open(os.path.join(STATIC_DIR, name), encoding="utf-8") as fh:
        return HTMLResponse(fh.read().replace("__APP_VERSION__", APP_VERSION),
                            headers=_PAGE_HEADERS)


@app.get("/", response_class=HTMLResponse)
def index():
    return _page("index.html")


@app.get("/admin", response_class=HTMLResponse)
def admin():
    return _page("admin.html")


def _gateway_status() -> dict:
    """The gateway as the admin panel shows it.  ``problem``: None, "settings",
    "unreachable", "identity" or "refused" (it gave no status)."""
    out = {"used": _GATEWAY_CONFIGURED, "problem": None, "version": None,
           "ollama_version": None, "queue": None, "counters": None, "models": None}
    if not _GATEWAY_CONFIGURED:
        return out
    if _GATEWAY is None:
        return {**out, "problem": "settings"}
    out["problem"] = _GATEWAY.problem()
    if out["problem"]:
        return out
    st = _GATEWAY.status()
    if st is None:
        return {**out, "problem": "refused"}
    return {**out, "version": (st.get("gateway") or {}).get("version"),
            "ollama_version": (st.get("ollama") or {}).get("version"),
            **{k: st.get(k) for k in ("queue", "counters", "models")}}


def _polyglot_status() -> dict:
    out = {"used": _polyglot_enabled(), "ok": False, "version": None}
    if out["used"] and _POLYGLOT is not None:
        try:
            out["version"] = _POLYGLOT.version()
            out["ok"] = True
        except polyglot_client.PolyglotError:
            pass
    return out


def _docutranslate_status() -> dict:
    """``used`` with no formats: asked for, but the settings are not valid."""
    out = {"used": _DOC_ADAPTER is not None or bool(_DOC_REFUSED), "ok": False,
           "version": None, "formats": [], "refused_formats": sorted(_DOC_REFUSED)}
    if _DOC_ADAPTER is not None:
        info = _DOC_ADAPTER.health()
        out.update(ok=info.ok, version=info.version, formats=list(_DOC_ADAPTER.cfg.formats))
    return out


def _model_server_status() -> dict:
    started = time.perf_counter()
    models, ok, error = [], False, None
    try:
        resp = _llm_get_tags(timeout=5)
        if resp.status_code == 200:
            models = [m.get("name", "") for m in resp.json().get("models", [])]
            ok = True
        else:
            error = f"HTTP {resp.status_code}"
    except Exception as exc:
        error = str(exc)
    return {"ollama_ok": ok, "ollama_error": error, "models": models,
            "ollama_latency_ms": round((time.perf_counter() - started) * 1000)}


@app.get("/admin/status")
def admin_status():
    # asked side by side: a service that does not answer delays the page once
    checks = (_model_server_status, _gpu_status, _gateway_status, _polyglot_status,
              _docutranslate_status)
    with ThreadPoolExecutor(len(checks)) as pool:
        llm, gpu, gateway, polyglot, docutranslate = pool.map(lambda check: check(), checks)
    names = {"model": "model", "text_model": "polyglot_model", "builtin_model": "builtin_model"}
    models = {k: CFG.get(name, "") for k, name in names.items()}
    online_users, online_clients = _online_sessions_snapshot()
    options = _document_options()
    return JSONResponse({
        "version": APP_VERSION,
        "settings_problem": SETTINGS_PROBLEM,
        **llm,
        **models,
        **{k + "_available": name in llm["models"] for k, name in models.items()},
        "models_count": len(llm["models"]),
        "gateway": gateway,
        "polyglot": polyglot,
        "docutranslate": docutranslate,
        # formats of the built-in engine: most settings of the model are for them
        "builtin_formats": [f for f in options["formats"] if _doc_engine_for(f) is None],
        "online_users": online_users,
        "online_clients": online_clients,
        "gpu": gpu,
        "maintenance": bool(CFG.get("maintenance")),
        # set on the server, not in the panel
        "server_limits": {"jobs_per_browser": _active.max_per_owner, "jobs": _active.max_total,
                          "docutranslate_jobs": _DOC_ADAPTER.cfg.max_active_jobs if _DOC_ADAPTER else None},
        "active_jobs": len(_active),
        "oldest_job_ms": max((j.times(None)["total_ms"] for j in _active.all()), default=0),
        "server_memory": _server_memory(),
        "stored_results": len(_results),
        "result_memory": {"bytes": _results.total_bytes(), "max_bytes": RESULT_MAX_MB * _MIB},
        "input_memory": _input_budget.snapshot(),
        "parse_memory": _parse_budget.snapshot(),
        "upload_cap_mb": INPUT_MAX_MB,
        "queued_jobs": _llm.stats()["waiting"],
        "llm_slots": _llm.stats(),
        "jobs_by_kind": _active.count_by_kind(),
    }, headers=_NO_STORE)


def _server_memory() -> dict | None:
    """Memory of the container if it has a limit, else of the whole server."""
    def read(name: str) -> str:
        with open("/sys/fs/cgroup/" + name, encoding="ascii") as fh:
            return fh.read()

    try:
        limit = read("memory.max").strip()
        if limit != "max":
            cache = int(re.search(r"^inactive_file (\d+)$", read("memory.stat"), re.M)[1])
            return {"bytes": max(0, int(read("memory.current")) - cache), "max_bytes": int(limit)}
    except (OSError, ValueError, TypeError):
        pass
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            info = {k: int(v.split()[0]) * 1024 for k, v in (line.split(":") for line in fh)}
        return {"bytes": info["MemTotal"] - info["MemAvailable"], "max_bytes": info["MemTotal"]}
    except (OSError, ValueError, KeyError, IndexError):
        return None


@app.get("/admin/jobs")
def admin_jobs():
    """Running jobs, without names and content; the oldest first."""
    jobs = sorted(_active.all(), key=lambda j: -j.times(None)["total_ms"])
    with ThreadPoolExecutor(8) as pool:
        states = list(pool.map(_job_state, jobs))
    return JSONResponse({"jobs": [
        {"id": j.request_id, "ip": j.ip, "kind": j.kind,
         "format": j.file_ext if j.file_ext in (None, *_FILE_FORMATS) else "інший",
         "chars": j.chars, "size_bytes": j.size_bytes, "pct": j.progress()["pct"], **st}
        for j, st in zip(jobs, states)]}, headers=_NO_STORE)


@app.post("/admin/jobs/{request_id}/cancel")
def admin_cancel_job(request_id: str, request: Request):
    job = _active.find(request_id)
    if job is None:
        return JSONResponse({"error": "Це завдання вже завершилося"}, status_code=404)
    job.by_admin = True
    _stop_job(job)
    _journal("job_cancelled", _ip(request), kind=job.kind, user_ip=job.ip,
             seconds=round(job.times(None)["total_ms"] / 1000))
    return JSONResponse({"ok": True})


class MaintenanceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


@app.post("/admin/maintenance")
def admin_maintenance(data: MaintenanceUpdate, request: Request):
    """Kept in the settings file, so it also lasts over the restart of an update."""
    with _config_lock:
        if bool(CFG.get("maintenance")) != data.enabled:
            try:
                _apply_settings({"maintenance": data.enabled})
            except OSError as e:
                log.error("Maintenance mode not saved: %s", type(e).__name__)
                return JSONResponse({"error": "Не вдалося записати файл налаштувань на сервері"},
                                    status_code=500)
            _journal("maintenance", _ip(request), enabled=data.enabled)
    return JSONResponse({"ok": True, "maintenance": data.enabled})


def _stat_for_page(row: dict) -> dict:
    """With the UTC offset, so that the browser shows the time of the reader,
    and with the words for the error code."""
    row = {k: v for k, v in row.items() if k != "filename"}
    try:
        row["time"] = datetime.datetime.fromisoformat(
            row["timestamp"]).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError):
        row["time"] = None
    row["error_text"] = error_codes.message(row["error"]) if row["error"] else None
    return row


@app.get("/admin/stats")
def admin_stats(limit: int = 100):
    limit = max(1, min(limit, 1000))
    return JSONResponse({
        "summary": get_stats_summary(),
        "recent": [_stat_for_page(r) for r in get_recent_stats(limit)],
        "retention_days": CFG.get("stats_retention_days", 30),
    }, headers=_NO_STORE)


@app.get("/admin/usage")
def admin_usage(since: float = Query(ge=0, le=1e11)):
    """``since``: seconds since 1970; the page knows when the day of its reader began."""
    with _stats_conn() as conn:
        data = usage_stats.usage(conn, since)
    for row in data["by_ip"]:
        row["last"] = datetime.datetime.fromisoformat(row["last"]).timestamp()
    return JSONResponse({**data, "retention_days": CFG.get("stats_retention_days", 30)},
                        headers=_NO_STORE)


@app.get("/admin/usage/export")
def admin_usage_export(what: Literal["ip", "jobs"], since: float = Query(ge=0, le=1e11),
                       offset: int = Query(0, ge=-840, le=840)):
    with _stats_conn() as conn:
        if what == "ip":
            content = usage_stats.by_ip_csv(usage_stats.usage(conn, since)["by_ip"], offset)
        else:
            content = usage_stats.jobs_csv(usage_stats.jobs(conn, since), offset, error_codes.message)
    return Response(content=content, media_type="text/csv; charset=utf-8", headers={
        **_NO_STORE, "Content-Disposition": f"attachment; filename=interpres-atom-{what}.csv"})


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
        "npp_terms": len(_NPP_TERMS),
        "custom": [{"en": e.en, "uk": e.uk, "domain": e.domain, "note": e.note}
                   for e in custom[:500]],
    })


@app.post("/admin/glossary")
async def admin_glossary_upload(request: Request, file: UploadFile = File(...), mode: str = Form("merge")):
    """Upload a CSV/TBX glossary; ``mode`` is ``merge`` (default) or ``replace``."""
    data = await _read_upload_limited(file, 5 * 1024 * 1024)
    await file.close()
    if data is None:
        return JSONResponse({"error": "Файл глосарію завеликий (максимум 5 MB)"}, status_code=413)
    try:
        entries = glossary_mod.parse_file(file.filename or "", data)
    except UnicodeDecodeError:
        return JSONResponse({"error": "Файл не в кодуванні UTF-8. Збережіть його як "
                                      "«CSV UTF-8»"}, status_code=400)
    except glossary_mod.GlossaryError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not entries:
        return JSONResponse({"error": "У файлі не знайдено пар термінів EN/UK"}, status_code=400)
    with _glossary_lock:
        if mode == "merge":
            new_keys = {e.en.lower() for e in entries}
            entries = entries + [e for e in _custom_glossary_entries() if e.en.lower() not in new_keys]
        _save_glossary(entries)
    _journal("glossary_upload", _ip(request), mode="merge" if mode == "merge" else "replace",
             terms=len(entries))
    return JSONResponse({"ok": True, "custom_terms": len(entries), "active_terms": len(GLOSSARY)})


@app.get("/admin/glossary/export")
def admin_glossary_export():
    return Response(
        content=glossary_mod.to_csv(_custom_glossary_entries()),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=glossary_custom.csv"},
    )


@app.post("/admin/glossary/clear")
def admin_glossary_clear(request: Request):
    with _glossary_lock:
        try:
            os.remove(GLOSSARY_CUSTOM)
        except FileNotFoundError:
            pass
        reload_glossary()
    _journal("glossary_clear", _ip(request))
    return JSONResponse({"ok": True, "active_terms": len(GLOSSARY)})


@app.post("/admin/stats/clear")
def admin_stats_clear(request: Request):
    clear_stats()
    _journal("stats_clear", _ip(request))
    return JSONResponse({"ok": True})


@app.get("/admin/log")
def admin_journal(limit: int = 200):
    with _stats_lock, _stats_conn() as conn:
        admin_log.purge(conn)
        conn.commit()
        rows = admin_log.recent(conn, max(1, min(limit, 1000)))
    return JSONResponse({"recent": rows, "keep_days": admin_log.KEEP_DAYS}, headers=_NO_STORE)


@app.get("/admin/backup")
def admin_backup_file(request: Request):
    now = datetime.datetime.now(datetime.timezone.utc)
    content = admin_backup.build(CFG, ConfigUpdate.model_fields, _custom_glossary_entries(),
                                 ANNOUNCEMENT.get(), APP_VERSION, now.isoformat(timespec="seconds"))
    _journal("backup", _ip(request), terms=len(content["glossary"]))
    return Response(
        content=json.dumps(content, ensure_ascii=False, indent=1).encode("utf-8"),
        media_type="application/json",
        headers={**_NO_STORE, "Content-Disposition":
                 f"attachment; filename=interpres-atom-{now:%Y-%m-%d}.json"})


@app.post("/admin/restore")
async def admin_restore(request: Request, file: UploadFile = File(...), check: bool = Form(True)):
    """``check``: only tell what the copy would change."""
    data = await _read_upload_limited(file, admin_backup.MAX_MB * _MIB)
    await file.close()
    if data is None:
        return JSONResponse({"error": f"Файл завеликий (максимум {admin_backup.MAX_MB} МБ)"},
                            status_code=413)
    return await run_in_threadpool(_restore, data, check, _ip(request))


def _restore(data: bytes, check: bool, ip: str) -> JSONResponse:
    try:
        settings, terms, notice = admin_backup.parse(data, ConfigUpdate, DEFAULTS)
    except admin_backup.BackupError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    settings = _with_builtin(settings)
    if check:
        return JSONResponse({
            "changes": admin_log.setting_changes(CFG, {**CFG, **settings}, settings),
            "terms": len(terms), "current_terms": len(_custom_glossary_entries())})
    done = []
    try:
        changes = _apply_settings(settings)
        done.append("налаштування")
        with _glossary_lock:
            _save_glossary(terms)
        done.append("глосарій")
        ANNOUNCEMENT.update(notice)
    except OSError as e:
        log.error("Restore failed: %s", type(e).__name__)
        if done:
            _journal("restore", ip, complete=False)
        return JSONResponse({"error": "Не вдалося записати файл на сервері. Відновлено: "
                             + (", ".join(done) or "нічого")}, status_code=500)
    _journal("restore", ip, complete=True, changes=changes, terms=len(terms))
    return JSONResponse({"ok": True})



@app.get("/announcement")
def get_announcement():
    return JSONResponse({**ANNOUNCEMENT.public(), "maintenance": bool(CFG.get("maintenance"))},
                        headers={"Cache-Control": "no-store"})


@app.get("/admin/announcement")
def admin_get_announcement():
    return JSONResponse(ANNOUNCEMENT.get(), headers={"Cache-Control": "no-store"})


@app.post("/admin/announcement")
def admin_set_announcement(data: AnnouncementUpdate, request: Request):
    try:
        saved = ANNOUNCEMENT.update(data)
    except AnnouncementConflict as exc:
        return JSONResponse({"ok": False, "error": str(exc), "announcement": ANNOUNCEMENT.get()},
                            status_code=409)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        log.error(f"Announcement save failed: {exc}")
        return JSONResponse({"ok": False, "error": "Не вдалося зберегти"}, status_code=500)
    _journal("announcement", _ip(request), enabled=saved["enabled"], level=saved["level"])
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
    options = _document_options()
    upload_mb = {f: _max_upload_mb(f) for f in options["formats"]}
    return JSONResponse({
        "max_chars":     CFG.get("max_chars",     30000),
        "max_pdf_pages": CFG.get("max_pdf_pages", 10),
        "max_upload_mb": max(upload_mb.values(), default=0),
        "upload_mb": upload_mb,
        "text_engine": "polyglot" if _polyglot_enabled() else "adapter",
        **options,
        "result_ttl_min": RESULT_TTL // 60,
    })


@app.get("/admin/gpu-history")
def admin_gpu_history(hours: int = 3):
    return JSONResponse({
        "hours": max(1, min(hours, GPU_HISTORY_HOURS)),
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


def _apply_settings(updates: dict) -> list[dict]:
    """Save, then use; returns the changes for the journal."""
    global CFG, SETTINGS_PROBLEM
    with _config_lock:
        cfg = {**CFG, **updates}
        if not updates.get("polyglot_model", "").strip():
            cfg["polyglot_model"] = CFG.get("polyglot_model", "")
        # --set-admin-password may have been run since the start
        stored, problem = settings_file.load(CONFIG_FILE)
        if not problem and stored.get("auth_pass_hash"):
            cfg = {k: v for k, v in cfg.items() if k not in SECRET_CONFIG_KEYS}
            cfg["auth_pass_hash"] = stored["auth_pass_hash"]
        changes = admin_log.setting_changes(CFG, cfg, ConfigUpdate.model_fields)
        save_config(cfg)
        CFG, SETTINGS_PROBLEM = cfg, None
    return changes


def _save_settings(updates: dict, ip: str) -> JSONResponse | None:
    try:
        changes = _apply_settings(updates)
    except OSError as e:
        log.error("Settings not saved: %s", type(e).__name__)
        return JSONResponse({"ok": False, "error": "Не вдалося записати файл налаштувань на сервері"},
                            status_code=500)
    if changes:
        _journal("settings", ip, changes=changes)
    return None


@app.post("/config")
def post_config(data: ConfigUpdate, request: Request):
    """All settings at once, for scripts; the panel uses PATCH."""
    # what an older script leaves out: see _with_builtin, the limit per IP stays
    settings = _with_builtin(data.model_dump(exclude_unset=True))
    return _save_settings(settings, _ip(request)) or JSONResponse({"ok": True})


class ConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changes: dict
    base: dict          # the same settings as the administrator saw them


@app.patch("/config")
def patch_config(data: ConfigPatch, request: Request):
    """Only the settings that were edited.  If somebody else has changed one
    of them meanwhile, nothing is saved: 409 with the current values."""
    if not data.changes or set(data.changes) != set(data.base):
        return JSONResponse({"error": "Немає змін або початкових значень"}, status_code=400)
    try:
        checked = ConfigUpdate.model_validate(
            {**{n: DEFAULTS[n] for n in ConfigUpdate.model_fields}, **data.changes}).model_dump()
    except ValidationError as e:
        return JSONResponse({"detail": e.errors(include_url=False, include_input=False,
                                                include_context=False)}, status_code=422)
    changes = {n: checked[n] for n in data.changes}
    with _config_lock:
        conflicts = [n for n, new in changes.items()
                     if CFG.get(n) != data.base[n] and CFG.get(n) != new]
        if conflicts:
            return JSONResponse({"error": "Інший адміністратор уже змінив ці налаштування",
                                 "conflicts": conflicts, "config": _public_config(CFG)}, status_code=409)
        failed = _save_settings(changes, _ip(request))
        return failed or JSONResponse({"ok": True, "config": _public_config(CFG)})


@app.get("/jobs/{request_id}/progress")
def job_progress(request_id: str, request: Request):
    job = _active.get(request_id, _owner(request))
    headers = {"Cache-Control": "no-store"}
    if job is None:
        return JSONResponse({"error": "not found"}, status_code=404, headers=headers)
    data = job.progress()
    data.update(_job_state(job))
    return JSONResponse(data, headers=headers)


def _job_link(job: Job):
    """The link to the gateway that carries the calls of this job."""
    return {"polyglot": _POLYGLOT_GATEWAY, "docutranslate": _DOC_GATEWAY}.get(job.engine) or _GATEWAY


def _job_state(job: Job) -> dict:
    link = _job_link(job)
    state = _gateway_job_state(job.request_id, link) if link is not None else _llm.job_state(job)
    state = {**state, **job.times(state.get("waited_ms"))}
    return {**state, "state": "stopped"} if job.is_set() else state


def _stop_job(job: Job) -> None:
    """Also drops its queued and running calls at the gateway."""
    job.set()
    link = _job_link(job)
    if link is not None:
        _gateway_cancel(job.request_id, link)


@app.post("/stop/{request_id}")
def stop_translation(request_id: str, request: Request):
    job = _active.get(request_id, _owner(request))
    if job is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    _stop_job(job)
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
            _GATEWAY.base_url, CFG["builtin_model"],
            headers=_GATEWAY.credentials(owner, request_id),
            queue_timeout=_GATEWAY.queue_timeout, **common)
        slot, heartbeat = None, _gateway_heartbeat(request_id)
    else:
        client = text_adapter.OllamaChatClient(CFG["base_url"], CFG["builtin_model"], **common)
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
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT, chars=len(req.text))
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
            _finish_job(
                request_id, stop_event,
                ip=client_ip, kind="text", filename=None, file_ext=None,
                lang_from=req.lang_from, lang_to=req.lang_to,
                chars=len(req.text), pages=None,
                duration=round(time.time() - started, 2),
                status=final_status, error=final_error,
            )

    return JobStream(_with_reason(stop_event, generate()), headers={"Cache-Control": "no-store"})


@app.post("/translate")
def translate(req: TranslateRequest, request: Request):
    if _text_engine() == "v2":
        return _translate_v2(req, request)
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT, chars=len(req.text))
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
            _finish_job(
                request_id, stop_event,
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

    return JobStream(_with_reason(stop_event, generate()))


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
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT, chars=len(req.text))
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
            _finish_job(request_id, stop_event, _POLYGLOT_GATEWAY,
                     ip=client_ip, kind="polyglot", filename=None, file_ext=None,
                     lang_from=req.lang_from, lang_to=req.lang_to,
                     chars=len(req.text), pages=None,
                     duration=round(time.time() - started, 2),
                     status=final_status, error=final_error)

    return JobStream(_with_reason(stop_event, generate()), headers=_POLYGLOT_HEADERS)


@app.post("/translate-html")
def translate_html(req: TranslateHtmlRequest, request: Request):
    """Translate HTML preserving formatting tags — text nodes only."""
    request_id, stop_event, rejected = _start_job(request, KIND_TEXT, chars=len(req.html))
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
            _finish_job(
                request_id, stop_event,
                ip=client_ip, kind="text", filename=None, file_ext=None,
                lang_from=req.lang_from, lang_to=req.lang_to,
                chars=len(req.html), pages=None,
                duration=round(time.time() - started, 2),
                status=final_status, error=final_error,
            )

    return JobStream(_with_reason(stop_event, generate()))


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
    if CFG.get("maintenance"):
        await file.close()
        return _refuse(503, MSG_MAINTENANCE)
    max_upload_mb = _max_upload_mb(ext)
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
        return _refuse(status, text)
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


def _refuse(status: int, text: str) -> StreamingResponse:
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
    request_id, stop_event, rejected = _start_job(request, KIND_FILE, file_ext=ext,
                                                   size_bytes=len(content))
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
            _finish_job(
                request_id, stop_event,
                ip=client_ip,
                kind="file",
                filename=filename,
                file_ext=ext,
                lang_from=lang_from,
                lang_to=lang_to,
                chars=meta.get("chars"),
                pages=meta.get("pages"),
                size_bytes=len(content),
                duration=round(time.time() - started, 2),
                status=final_status,
                error=final_error,
            )

    return JobStream(_with_reason(stop_event, generate()), on_close=parse_lease.release, heavy=True)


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
            # the admin's limit can change at any time and is checked before
            "max_upload_bytes": INPUT_MAX_MB * _MIB,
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
    formats = [f for f in _FILE_FORMATS if f not in _DOC_REFUSED]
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
    request_id, job, rejected = _start_job(request, KIND_FILE, file_ext=ext, size_bytes=len(content))
    if rejected:
        return rejected
    job.engine = "docutranslate"

    def sse(data: dict) -> str:
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    state = {"status": "error", "error": None, "job_id": None, "content": content,
             "finished": False}
    size = len(content)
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
            _finish_job(request_id, job, link, size_bytes=size,
                     ip=client_ip, kind="file", filename=filename, file_ext=ext,
                     lang_from=lang_from, lang_to=lang_to, chars=None, pages=None,
                     duration=round(time.time() - started, 2),
                     status=state["status"], error=state["error"])

    return JobStream(_with_reason(job, generate()), on_close=parse_lease.release, heavy=True,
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
    _journal("password_changed")
    if SETTINGS_PROBLEM == "lost":
        print("Файл налаштувань був пошкоджений: діють типові налаштування, старий файл "
              f"збережено як {CONFIG_FILE}.damaged.")
    print(f"Пароль збережено як хеш у {CONFIG_FILE}. Перезапустіть сервіс.")
    return 0


_MB = 1024 * 1024


def _body_limit_for(path: str):
    """(max body bytes, answer as SSE, message) for a request path."""
    if path == "/translate-file":
        # the format is not known before the body is read
        mb = max(map(_max_upload_mb, _FILE_FORMATS))
        return mb * _MB + _FORM_OVERHEAD, True, f"Файл завеликий: максимальний розмір {mb} MB"
    if path == "/admin/glossary":
        return 5 * _MB + 64 * 1024, False, "Файл глосарію завеликий (максимум 5 MB)"
    if path == "/admin/restore":
        return admin_backup.MAX_MB * _MB + 64 * 1024, False, f"Файл завеликий (максимум {admin_backup.MAX_MB} МБ)"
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
