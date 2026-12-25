"""Usage of the server for a period: totals, by IP address, by hour, CSV.

It reads the ``stats`` table, which holds numbers only: no file names, no
text.  Its timestamps are in the time zone of the server, without an offset.
"""

import csv
import datetime
import io

# given to the user, also if a check found lost or changed content
_GIVEN = "(status = 'success' OR error = 'doc_needs_review')"
_TOTALS = f"""
    COUNT(*) AS jobs,
    COALESCE(SUM(kind != 'file'), 0) AS texts,
    COALESCE(SUM(kind = 'file'), 0) AS files,
    COALESCE(SUM(status = 'error'), 0) AS errors,
    COALESCE(SUM(status = 'stopped'), 0) AS stopped,
    COALESCE(SUM(CASE WHEN {_GIVEN} THEN chars END), 0) AS chars,
    COALESCE(SUM(CASE WHEN {_GIVEN} THEN size_bytes END), 0) AS bytes,
    COALESCE(SUM(CASE WHEN {_GIVEN} THEN pages END), 0) AS pages,
    COALESCE(SUM(MAX(0, duration * 1000 - COALESCE(waited_ms, 0))), 0) AS worked_ms,
    AVG(waited_ms) AS waited_avg_ms,
    MAX(waited_ms) AS waited_max_ms
"""


def migrate(conn) -> None:
    """Columns that a database of an older version does not have."""
    have = {row[1] for row in conn.execute("PRAGMA table_info(stats)")}
    for name in ("waited_ms", "size_bytes"):
        if name not in have:
            conn.execute(f"ALTER TABLE stats ADD COLUMN {name} INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stats_timestamp ON stats(timestamp)")


def _stored(since: float) -> str:
    return datetime.datetime.fromtimestamp(since).isoformat(timespec="seconds")


def usage(conn, since: float) -> dict:
    """``hours`` holds only hours with jobs, each with the time it began."""
    start = (_stored(since),)
    hours = conn.execute("SELECT substr(timestamp, 1, 13) AS hour, COUNT(*) AS jobs, "
                         "SUM(status = 'error') AS errors FROM stats WHERE timestamp >= ? "
                         "GROUP BY hour ORDER BY hour", start)
    first = conn.execute("SELECT MIN(timestamp) FROM stats").fetchone()[0]
    return {
        "total": dict(conn.execute(f"SELECT {_TOTALS} FROM stats WHERE timestamp >= ?", start).fetchone()),
        "by_ip": [dict(r) for r in conn.execute(
            f"SELECT ip, {_TOTALS}, MAX(timestamp) AS last FROM stats WHERE timestamp >= ? "
            "GROUP BY ip ORDER BY jobs DESC, ip", start)],
        "hours": [{"time": _epoch(r["hour"] + ":00"), "jobs": r["jobs"], "errors": r["errors"]}
                  for r in hours],
        "first": _epoch(first) if first else None,
    }


def _epoch(stored: str) -> float:
    return datetime.datetime.fromisoformat(stored).timestamp()


def jobs(conn, since: float) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT timestamp, ip, kind, file_ext, lang_from, lang_to, chars, size_bytes, pages, "
        "duration, waited_ms, status, error FROM stats WHERE timestamp >= ? ORDER BY id", (_stored(since),))]


# ── CSV ─────────────────────────────────────────────────────────────────────
def _csv(header, rows) -> bytes:
    """For Excel with Ukrainian settings: ``;``, a BOM and whole numbers only."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def _time(stored: str, zone: datetime.tzinfo) -> str:
    return datetime.datetime.fromisoformat(stored).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")


def _zone(offset: int) -> datetime.timezone:
    return datetime.timezone(datetime.timedelta(minutes=offset))


def _seconds(ms) -> int | str:
    return "" if ms is None else round(ms / 1000)


def by_ip_csv(rows: list[dict], offset: int) -> bytes:
    """``offset``: minutes from UTC to the time of the reader."""
    zone = _zone(offset)
    return _csv(("IP", "Завдань", "Текстів", "Документів", "Помилок і неповних", "Скасованих",
                 "Символів", "Обсяг файлів, КБ", "Сторінок PDF", "Виконання, с",
                 "Середнє очікування в черзі, с", "Найдовше очікування в черзі, с",
                 f"Останнє завдання ({zone})"),
                ((r["ip"], r["jobs"], r["texts"], r["files"], r["errors"], r["stopped"], r["chars"],
                  round(r["bytes"] / 1024), r["pages"], _seconds(r["worked_ms"]),
                  _seconds(r["waited_avg_ms"]), _seconds(r["waited_max_ms"]), _time(r["last"], zone))
                 for r in rows))


_RESULTS = {"success": "успішно", "error": "помилка", "stopped": "скасовано"}


def jobs_csv(rows: list[dict], offset: int, message) -> bytes:
    """``message``: words for an error code."""
    zone = _zone(offset)
    return _csv((f"Час ({zone})", "IP", "Що", "З мови", "На мову", "Символів", "Розмір файла, КБ",
                 "Сторінок PDF", "Тривалість, с", "З них у черзі, с", "Результат", "Причина"),
                ((_time(r["timestamp"], zone), r["ip"],
                  (r["file_ext"] or "файл").upper() if r["kind"] == "file" else "текст",
                  r["lang_from"], r["lang_to"], r["chars"],
                  "" if r["size_bytes"] is None else -(-r["size_bytes"] // 1024), r["pages"],
                  round(r["duration"] or 0), _seconds(r["waited_ms"]),
                  "неповний" if r["error"] == "doc_needs_review" else _RESULTS.get(r["status"], r["status"]),
                  message(r["error"]) if r["error"] else "") for r in rows))
