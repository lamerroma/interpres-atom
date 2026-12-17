"""Shared, fair scheduler for requests to the LLM server (one GPU).

Every call to Ollama — from text, HTML or document jobs of any user — must
hold a slot.  The number of slots is the number of concurrent LLM requests
the GPU is allowed to serve (1 by default).

Slots are granted per LLM call, not per job, so a long document gives the
GPU back between its chunks.  When the slot frees up, the next waiter is
chosen so that:

* text and document jobs alternate when both are waiting, so a short text
  never waits behind a whole document and documents are not starved by a
  stream of short texts;
* within one kind, the owner that was served least recently goes first, so
  one user with several jobs cannot crowd out others;
* otherwise first come, first served.

A job that already holds a slot may re-enter (nested helper calls) without
deadlocking.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field

KIND_TEXT = "text"
KIND_FILE = "file"


@dataclass(eq=False)
class _Waiter:
    job: object
    owner: str | None
    kind: str
    seq: int
    granted: threading.Event = field(default_factory=threading.Event)


class SchedulerStopped(Exception):
    """Raised when a job is cancelled while it waits for a slot."""


class LLMScheduler:
    def __init__(self, slots: int = 1):
        self.slots = max(1, int(slots))
        self._cond = threading.Condition()
        self._waiting: list[_Waiter] = []
        self._holders: dict[object, int] = {}  # job -> re-entry depth
        self._seq = itertools.count()
        self._last_kind: str | None = None
        self._owner_served: dict[str | None, int] = {}
        self._served = itertools.count(1)

    # ── public API ──────────────────────────────────────────────────────────
    def slot(self, job, poll: float = 0.5):
        """Context manager: block until ``job`` holds a slot.

        ``job`` is usually the job's stop event; if it has ``owner``/``kind``
        attributes they are used for fairness.  If the event is set while
        waiting, ``SchedulerStopped`` is raised.
        """
        return _Slot(self, job, poll)

    def position(self, job) -> int:
        """0 if ``job`` holds a slot, otherwise how many requests go first."""
        with self._cond:
            if job in self._holders:
                return 0
            order = self._grant_order()
            for i, w in enumerate(order):
                if w.job is job:
                    return i + len(self._holders)
            return len(self._holders) + len(order)

    def job_state(self, job) -> dict:
        """Atomic snapshot; no identifiers or details of other jobs."""
        with self._cond:
            if job in self._holders:
                return {"state": "running", "ahead": 0}
            for i, waiter in enumerate(self._grant_order()):
                if waiter.job is job:
                    return {"state": "waiting", "ahead": i + len(self._holders)}
            return {"state": "outside", "ahead": None}

    def stats(self) -> dict:
        with self._cond:
            return {
                "slots": self.slots,
                "busy": len(self._holders),
                "waiting": len(self._waiting),
            }

    def request(self, job) -> "Ticket":
        """Join the queue without blocking; use ``Ticket.wait`` / ``close``."""
        owner = getattr(job, "owner", None)
        kind = getattr(job, "kind", KIND_TEXT)
        with self._cond:
            ticket = Ticket(self, job)
            if job in self._holders:
                self._holders[job] += 1
                ticket._waiter = None
                ticket._granted = True
                return ticket
            ticket._waiter = _Waiter(job, owner, kind, next(self._seq))
            self._waiting.append(ticket._waiter)
            self._dispatch()
            return ticket

    # ── internals ───────────────────────────────────────────────────────────
    def _acquire(self, job, poll: float) -> None:
        ticket = self.request(job)
        try:
            while not ticket.wait(poll):
                if _is_set(job):
                    raise SchedulerStopped()
        except BaseException:
            ticket.close()
            raise

    def _release(self, job) -> None:
        with self._cond:
            self._release_locked(job)

    def _release_locked(self, job) -> None:
        depth = self._holders.get(job)
        if depth is None:
            return
        if depth > 1:
            self._holders[job] = depth - 1
            return
        del self._holders[job]
        self._dispatch()
        self._cond.notify_all()

    def _dispatch(self) -> None:
        while len(self._holders) < self.slots and self._waiting:
            nxt = self._grant_order()[0]
            self._waiting.remove(nxt)
            self._holders[nxt.job] = 1
            self._last_kind = nxt.kind
            self._owner_served[nxt.owner] = next(self._served)
            nxt.granted.set()
            self._cond.notify_all()

    def _grant_order(self) -> list[_Waiter]:
        """Waiters in the order they would be served right now."""
        # Simulate successive grants so position() matches real behaviour.
        pending = list(self._waiting)
        last_kind = self._last_kind
        served = dict(self._owner_served)
        tick = itertools.count(10**12)
        order = []
        while pending:
            kinds = {w.kind for w in pending}
            pool = pending
            if last_kind in kinds and len(kinds) > 1:
                pool = [w for w in pending if w.kind != last_kind]
            nxt = min(pool, key=lambda w: (served.get(w.owner, 0), w.seq))
            order.append(nxt)
            pending.remove(nxt)
            last_kind = nxt.kind
            served[nxt.owner] = next(tick)
        return order


class Ticket:
    """A place in the queue for one job; holds the slot once granted."""

    def __init__(self, scheduler: LLMScheduler, job):
        self._s = scheduler
        self.job = job
        self._waiter: _Waiter | None = None
        self._granted = False
        self._closed = False

    def wait(self, timeout: float | None = None) -> bool:
        """Wait up to ``timeout`` seconds for the slot; True once held."""
        with self._s._cond:
            if not self._granted and self._waiter is not None:
                self._s._dispatch()
                if not self._waiter.granted.is_set():
                    self._s._cond.wait(timeout=timeout)
                self._granted = self._waiter.granted.is_set()
            return self._granted

    def close(self) -> None:
        """Leave the queue, or give the slot back if it was granted."""
        with self._s._cond:
            if self._closed:
                return
            self._closed = True
            if self._waiter is not None and self._waiter in self._s._waiting:
                self._s._waiting.remove(self._waiter)
                self._s._cond.notify_all()
            elif self._granted or (self._waiter and self._waiter.granted.is_set()):
                self._s._release_locked(self.job)


class _Slot:
    def __init__(self, scheduler: LLMScheduler, job, poll: float):
        self._s = scheduler
        self._job = job
        self._poll = poll

    def __enter__(self):
        self._s._acquire(self._job, self._poll)
        return self

    def __exit__(self, *exc):
        self._s._release(self._job)
        return False


def _is_set(job) -> bool:
    is_set = getattr(job, "is_set", None)
    return bool(is_set()) if callable(is_set) else False

