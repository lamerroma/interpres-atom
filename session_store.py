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


class ResultStore:
    """Thread-safe, owner-bound, TTL-limited in-memory result storage."""

    def __init__(self, ttl_seconds: float, clock=time.monotonic):
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._items: dict[str, StoredResult] = {}
        self._lock = threading.Lock()

    def put(self, owner: str, filename: str, data: bytes, mime: str) -> str:
        result_id = secrets.token_urlsafe(24)
        with self._lock:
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

    def __init__(self, request_id: str, owner: str, kind: str):
        super().__init__()
        self.request_id = request_id
        self.owner = owner
        self.kind = kind
        self._progress_lock = threading.Lock()
        self._started = time.monotonic()
        self._work_started = None
        self._total = 0
        self._completed = 0
        self._unit = ""

    def begin_progress(self, total: int, unit: str) -> None:
        with self._progress_lock:
            self._total = max(0, total)
            self._completed = 0
            self._unit = unit
            self._work_started = time.monotonic()

    def set_completed(self, count: int) -> None:
        with self._progress_lock:
            self._completed = min(self._total, max(0, count))

    def advance_progress(self, count: int = 1) -> None:
        with self._progress_lock:
            self._completed = min(self._total, self._completed + max(0, count))

    def progress(self) -> dict:
        with self._progress_lock:
            now = time.monotonic()
            done, total = self._completed, self._total
            eta = None
            if self._work_started is not None and 0 < done < total:
                eta = round(max(1, (now - self._work_started) * (total - done) / done))
            return {
                "completed": done, "total": total, "unit": self._unit,
                # Reserve 100% for the actual downloadable result.
                "pct": min(99, int(done * 100 / total)) if total else 0,
                "elapsed": round(now - self._started),
                "eta_seconds": eta,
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

    def start(self, owner: str, kind: str = "text") -> tuple[str, Job]:
        request_id = secrets.token_urlsafe(16)
        job = Job(request_id, owner, kind)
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
            self._jobs[request_id] = job
        return request_id, job

    def finish(self, request_id: str) -> None:
        with self._lock:
            self._jobs.pop(request_id, None)

    def get(self, request_id: str, owner: str | None) -> Job | None:
        with self._lock:
            job = self._jobs.get(request_id)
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

