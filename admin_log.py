"""Journal of the administrator: what was changed, when and from which IP.

It holds no document text, file names, passwords or tokens: every caller
gives an action from ACTIONS and details made of setting names, counts and
settings values that ``setting_changes`` allows.
"""

import datetime
import json
from urllib.parse import urlsplit

ACTIONS = frozenset((
    "settings", "settings_recovered", "password_changed", "glossary_upload", "glossary_clear",
    "announcement", "stats_clear", "backup", "restore", "login_failed", "login_blocked",
    "job_cancelled", "maintenance"))
_LOGIN = ("login_failed", "login_blocked")
KEEP_DAYS = 180
KEEP_CHANGES = 5000
KEEP_LOGINS = 1000          # apart, so failed logins cannot push the changes out
_HIDDEN = "custom_prompt"   # free text: only that it was changed


def init(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS admin_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            ip TEXT,
            action TEXT NOT NULL,
            details TEXT NOT NULL
        )
    """)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _time(value: datetime.datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def purge(conn, now: datetime.datetime | None = None) -> None:
    conn.execute("DELETE FROM admin_log WHERE timestamp < ?",
                 (_time((now or _now()) - datetime.timedelta(days=KEEP_DAYS)),))


def add(conn, action: str, ip: str | None, details: dict) -> None:
    if action not in ACTIONS:
        raise ValueError("unknown action")
    conn.execute("INSERT INTO admin_log (timestamp, ip, action, details) VALUES (?, ?, ?, ?)",
                 (_time(_now()), ip, action, json.dumps(details, ensure_ascii=False)))
    purge(conn)
    login = action in _LOGIN
    same = f"action {'IN' if login else 'NOT IN'} {_LOGIN}"
    conn.execute(f"DELETE FROM admin_log WHERE {same} AND id NOT IN "
                 f"(SELECT id FROM admin_log WHERE {same} ORDER BY id DESC LIMIT ?)",
                 (KEEP_LOGINS if login else KEEP_CHANGES,))


def recent(conn, limit: int) -> list[dict]:
    rows = conn.execute("SELECT timestamp, ip, action, details FROM admin_log "
                        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [{"time": r["timestamp"], "ip": r["ip"], "action": r["action"],
             "details": json.loads(r["details"])} for r in rows]


def safe_url(value: str) -> str:
    """An address without a user name, password or parameters."""
    try:
        parts = urlsplit(value)
        host = parts.netloc.rpartition("@")[2]
        return f"{parts.scheme}://{host}{parts.path}" if host else "?"
    except ValueError:
        return "?"


def setting_changes(old: dict, new: dict, names) -> list[dict]:
    out = []
    for name in names:
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        change = {"field": name}
        if name != _HIDDEN:
            if name == "base_url":
                before, after = safe_url(str(before)), safe_url(str(after))
            change.update(old=before, new=after)
        out.append(change)
    return out
