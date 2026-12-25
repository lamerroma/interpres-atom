"""Per-client ownership and in-memory lifecycle for translation jobs and results.

Every browser gets an opaque, server-issued owner token in an HttpOnly cookie.
Running jobs and finished results are recorded together with that token, so a
job/result ID on its own never grants access: stop, download and preview only
work for the client that started the job.

Finished results live only in RAM and are removed when the client releases
them, when they expire (TTL), or on process restart.  Nothing is written to
disk.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from dataclasses import dataclass

OWNER_COOKIE = "ia_sid"
_OWNER_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def new_owner_token() -> str:
    return secrets.token_urlsafe(32)


def valid_owner_token(value: str | None) -> bool:
    return bool(value) and bool(_OWNER_RE.match(value))


@dataclass
class StoredResult:
    owner: str
    filename: str
    data: bytes
    mime: str
    expires_at: float
    preview_html: bytes | None = None


class ResultQuotaError(RuntimeError):
    """The result would not fit into the configured RAM quota."""


class ResultStore:
    """Thread-safe, owner-bound, TTL-limited in-memory result storage.

    Quotas (``None`` = unlimited) count the result file plus its preview:

    * ``max_owner_items`` / ``max_owner_bytes``: per client.  When a new
      result would exceed them, that client's own oldest results are dropped
      first; a single result larger than ``max_owner_bytes`` is refused.
    * ``max_total_bytes``: the whole server.  Other clients' results are never
      dropped to make room: the new result is refused instead.

    A refused ``put`` raises :class:`ResultQuotaError`; a preview that does not
    fit is not stored (``set_preview`` returns False).
    """

    def __init__(self, ttl_seconds: float, clock=time.monotonic,
                 max_total_bytes: int | None = None,
                 max_owner_bytes: int | None = None,
                 max_owner_items: int | None = None):
        self.ttl_seconds = ttl_seconds
        self.max_total_bytes = max_total_bytes
        self.max_owner_bytes = max_owner_bytes
        self.max_owner_items = max_owner_items
        self._clock = clock
        self._items: dict[str, StoredResult] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _size(item: StoredResult) -> int:
        return len(item.data) + len(item.preview_html or b"")

    def total_bytes(self) -> int:
        with self._lock:
            return sum(self._size(i) for i in self._items.values())

    def _purge_expired_locked(self) -> None:
        now = self._clock()
        for rid in [r for r, i in self._items.items() if i.expires_at <= now]:
            del self._items[rid]

    def _make_room_locked(self, owner: str, extra: int, keep: str | None = None) -> bool:
        """Drop ``owner``'s oldest results until ``extra`` more bytes (and,
        for a new result, one more item) fit.  Returns False if they cannot."""
        if self.max_owner_bytes is not None and extra > self.max_owner_bytes:
            return False
        if self.max_total_bytes is not None and extra > self.max_total_bytes:
            return False
        new_item = keep is None
        # Insertion order == age, so the first entries are the oldest.
        mine = [r for r, i in self._items.items() if i.owner == owner and r != keep]

        def owner_over():
            bytes_used = sum(self._size(self._items[r]) for r in mine)
            if keep is not None:
                bytes_used += self._size(self._items[keep])
            count = len(mine) + 1
            return ((self.max_owner_bytes is not None
                     and bytes_used + extra > self.max_owner_bytes)
                    or (new_item and self.max_owner_items is not None
                        and count > self.max_owner_items))

        def total_over():
            return (self.max_total_bytes is not None
                    and sum(self._size(i) for i in self._items.values()) + extra
                    > self.max_total_bytes)

        while mine and (owner_over() or total_over()):
            del self._items[mine.pop(0)]
        return not owner_over() and not total_over()

    def put(self, owner: str, filename: str, data: bytes, mime: str) -> str:
        result_id = secrets.token_urlsafe(24)
        with self._lock:
            self._purge_expired_locked()
            if not self._make_room_locked(owner, len(data)):
                raise ResultQuotaError("result quota exceeded")
            self._items[result_id] = StoredResult(
                owner=owner,
                filename=filename,
                data=data,
                mime=mime,
                expires_at=self._clock() + self.ttl_seconds,
            )
        return result_id

    def set_preview(self, result_id: str, owner: str, html: bytes) -> bool:
        with self._lock:
            item = self._get_locked(result_id, owner)
            if item is None:
                return False
            old = item.preview_html
            item.preview_html = None
            if not self._make_room_locked(owner, len(html), keep=result_id):
                item.preview_html = old
                return False
            item.preview_html = html
            return True

    def get(self, result_id: str, owner: str | None) -> StoredResult | None:
        with self._lock:
            return self._get_locked(result_id, owner)

    def release(self, result_ids, owner: str | None) -> int:
        """Delete the given results if they belong to ``owner``."""
        removed = 0
        with self._lock:
            for result_id in result_ids:
                if not isinstance(result_id, str):
                    continue
                item = self._items.get(result_id)
                if item is not None and owner and secrets.compare_digest(item.owner, owner):
                    del self._items[result_id]
                    removed += 1
        return removed

    def purge_expired(self) -> int:
        now = self._clock()
        with self._lock:
            expired = [rid for rid, item in self._items.items() if item.expires_at <= now]
            for rid in expired:
                del self._items[rid]
        return len(expired)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def _get_locked(self, result_id: str, owner: str | None) -> StoredResult | None:
        item = self._items.get(result_id)
        if item is None:
            return None
        if item.expires_at <= self._clock():
            del self._items[result_id]
            return None
        if not owner or not secrets.compare_digest(item.owner, owner):
            return None
        return item


class Job(threading.Event):
    """A running job: its stop flag plus who owns it and what kind it is."""

    engine: str | None = None        # "polyglot", "docutranslate"; None: built in
    by_admin = False                 # cancelled by the administrator

    def __init__(self, request_id: str, owner: str, kind: str, ip: str | None = None,
                 file_ext: str | None = None, size_bytes: int | None = None, chars: int | None = None):
        super().__init__()
        self.ip = ip
        self.file_ext = file_ext
        self.size_bytes = size_bytes
        self.chars = chars
        self.request_id = request_id
        self.owner = owner
        self.kind = kind
        self._progress_lock = threading.Lock()
        self._started = time.monotonic()
        self._total = 0
        self._completed = 0
        self._unit = ""

    def begin_progress(self, total: int, unit: str) -> None:
        with self._progress_lock:
            self._total = max(0, total)
            self._completed = 0
            self._unit = unit

    def set_completed(self, count: int) -> None:
        with self._progress_lock:
            self._completed = min(self._total, max(0, count))

    def advance_progress(self, count: int = 1) -> None:
        with self._progress_lock:
            self._completed = min(self._total, self._completed + max(0, count))

    def times(self, waited_ms: int | None) -> dict:
        """Waiting, work and the whole time; work is all that is not waiting."""
        total = round((time.monotonic() - self._started) * 1000)
        waited = None if waited_ms is None else min(waited_ms, total)
        return {"waited_ms": waited, "total_ms": total,
                "worked_ms": None if waited is None else total - waited}

    def progress(self) -> dict:
        with self._progress_lock:
            done, total = self._completed, self._total
            return {
                "completed": done, "total": total, "unit": self._unit,
                # Reserve 100% for the actual downloadable result.
                "pct": min(99, int(done * 100 / total)) if total else 0,
            }


class JobLimitError(Exception):
    """Raised when a client or the server already has too many jobs."""


class ActiveJobs:
    """Running jobs: request ID -> Job (owner, kind, stop flag)."""

    def __init__(self, max_per_owner: int = 0, max_total: int = 0):
        self.max_per_owner = max_per_owner
        self.max_total = max_total
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def start(self, owner: str, kind: str = "text", *, ip: str | None = None,
              max_per_ip: int = 0, **about) -> tuple[str, Job]:
        request_id = secrets.token_urlsafe(16)
        job = Job(request_id, owner, kind, ip, **about)
        with self._lock:
            if self.max_total and len(self._jobs) >= self.max_total:
                raise JobLimitError("Сервер перевантажений: забагато завдань у черзі. Спробуйте пізніше.")
            if self.max_per_owner:
                mine = sum(1 for j in self._jobs.values() if j.owner == owner)
                if mine >= self.max_per_owner:
                    raise JobLimitError(
                        f"У вас уже {mine} активних перекладів (максимум {self.max_per_owner}). "
                        "Дочекайтесь завершення або зупиніть один із них."
                    )
            if max_per_ip:
                same = sum(1 for j in self._jobs.values() if j.ip == ip)
                if same >= max_per_ip:
                    raise JobLimitError(
                        f"З вашої IP-адреси вже виконується перекладів: {same} (максимум {max_per_ip}, "
                        "спільно для всіх, хто працює з цієї адреси). Дочекайтесь завершення одного з них."
                    )
            self._jobs[request_id] = job
        return request_id, job

    def finish(self, request_id: str) -> None:
        with self._lock:
            self._jobs.pop(request_id, None)

    def find(self, request_id: str) -> Job | None:
        """Whoever owns it: for the administrator."""
        with self._lock:
            return self._jobs.get(request_id)

    def all(self) -> list[Job]:
        with self._lock:
            return list(self._jobs.values())

    def get(self, request_id: str, owner: str | None) -> Job | None:
        job = self.find(request_id)
        if job is None or not owner or not secrets.compare_digest(job.owner, owner):
            return None
        return job

    def stop(self, request_id: str, owner: str | None) -> bool:
        job = self.get(request_id, owner)
        if job is None:
            return False
        job.set()
        return True

    def count_by_kind(self) -> dict[str, int]:
        with self._lock:
            counts: dict[str, int] = {}
            for job in self._jobs.values():
                counts[job.kind] = counts.get(job.kind, 0) + 1
            return counts

    def __len__(self) -> int:
        with self._lock:
            return len(self._jobs)

