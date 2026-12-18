"""Async fair scheduler for the gateway (one event loop, no threads).

A ``Ticket`` is one model call.  It waits in the queue until a slot is free,
holds the slot while the call runs and gives it back in ``release()``, which
is idempotent and is always called from a ``finally`` block.  Ordering uses
``ollama_gateway.policy`` (the same rule as ``llm_scheduler``).

Owners and jobs are opaque tags namespaced by the client module, so module A
can neither see nor cancel jobs of module B.  Snapshots carry only counts.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from ollama_gateway.policy import KINDS, grant_order, next_waiter


class QueueFull(Exception):
    def __init__(self, scope: str):
        super().__init__(scope)
        self.scope = scope  # "total" | "owner"


class QueueTimeout(Exception):
    pass


class TicketCancelled(Exception):
    pass


class JobCancelled(Exception):
    """A new call arrived for a job that was cancelled (late chunk retry)."""


@dataclass(eq=False)
class Ticket:
    client: str
    owner: tuple            # (client, owner tag) – fairness key
    job: Optional[tuple]    # (client, job tag) or None
    kind: str
    seq: int
    enqueued_at: float
    granted: asyncio.Event = field(default_factory=asyncio.Event)
    granted_at: Optional[float] = None
    cancelled: bool = False
    task: Optional[asyncio.Task] = None
    state: str = "waiting"  # waiting | active | done

    @property
    def queue_wait(self) -> float:
        end = self.granted_at if self.granted_at is not None else time.monotonic()
        return max(0.0, end - self.enqueued_at)


class FairScheduler:
    def __init__(self, slots: int = 1, max_waiting: int = 200,
                 max_waiting_per_owner: int = 20, cancelled_job_ttl: float = 600.0):
        self.slots = max(1, int(slots))
        self.max_waiting = max_waiting
        self.max_waiting_per_owner = max_waiting_per_owner
        self._waiting: list[Ticket] = []
        self._active: set[Ticket] = set()
        self._seq = itertools.count()
        self._last_kind: Optional[str] = None
        self._owner_served: dict = {}
        self._stamp = itertools.count(1)
        self.counters: Counter = Counter()
        self.cancelled_job_ttl = cancelled_job_ttl
        self._cancelled_jobs: dict[tuple, float] = {}  # (client, job) -> expiry

    # ── queue ───────────────────────────────────────────────────────────────
    def submit(self, client: str, owner: Optional[str], job: Optional[str],
               kind: str) -> Ticket:
        if kind not in KINDS:
            raise ValueError("kind")
        owner_key = (client, owner or "")
        if job and self._is_cancelled_job((client, job)):
            self.counters["rejected_cancelled_job"] += 1
            raise JobCancelled()
        if len(self._waiting) >= self.max_waiting:
            self.counters["rejected_queue_full"] += 1
            raise QueueFull("total")
        if sum(1 for t in self._waiting if t.owner == owner_key) >= self.max_waiting_per_owner:
            self.counters["rejected_queue_full"] += 1
            raise QueueFull("owner")
        t = Ticket(client=client, owner=owner_key,
                   job=(client, job) if job else None, kind=kind,
                   seq=next(self._seq), enqueued_at=time.monotonic())
        self._waiting.append(t)
        self.counters["submitted"] += 1
        self._dispatch()
        return t

    async def wait(self, ticket: Ticket, timeout: float) -> None:
        """Wait for the slot. Raises QueueTimeout / TicketCancelled.

        On any exception (incl. task cancellation) the ticket leaves the
        queue or gives its slot back.
        """
        try:
            if ticket.cancelled:
                raise TicketCancelled()
            await asyncio.wait_for(ticket.granted.wait(), timeout)
            if ticket.cancelled:
                raise TicketCancelled()
        except asyncio.TimeoutError:
            self.release(ticket)
            self.counters["queue_timeouts"] += 1
            raise QueueTimeout() from None
        except BaseException:
            self.release(ticket)
            raise

    def release(self, ticket: Ticket) -> None:
        if ticket.state == "done":
            return
        if ticket.state == "waiting":
            if ticket in self._waiting:
                self._waiting.remove(ticket)
        else:
            self._active.discard(ticket)
        ticket.state = "done"
        self._dispatch()

    def _dispatch(self) -> None:
        while len(self._active) < self.slots and self._waiting:
            nxt = next_waiter(self._waiting, self._last_kind, self._owner_served)
            self._waiting.remove(nxt)
            self._active.add(nxt)
            nxt.state = "active"
            nxt.granted_at = time.monotonic()
            self._last_kind = nxt.kind
            self._owner_served[nxt.owner] = next(self._stamp)
            self.counters["granted"] += 1
            nxt.granted.set()

    def set_slots(self, slots: int) -> None:
        self.slots = max(1, int(slots))
        self._dispatch()

    # ── cancellation ────────────────────────────────────────────────────────
    def cancel_job(self, client: str, job: str) -> int:
        """Cancel every waiting/active call of ``job`` of ``client``."""
        key = (client, job)
        if self.cancelled_job_ttl > 0:
            self._cancelled_jobs[key] = time.monotonic() + self.cancelled_job_ttl
        hits = [t for t in list(self._waiting) + list(self._active) if t.job == key]
        for t in hits:
            self._cancel(t)
        self.counters["cancelled_by_api"] += len(hits)
        return len(hits)

    def _is_cancelled_job(self, key: tuple) -> bool:
        now = time.monotonic()
        for k in [k for k, exp in self._cancelled_jobs.items() if exp <= now]:
            del self._cancelled_jobs[k]
        return key in self._cancelled_jobs

    def _cancel(self, t: Ticket) -> None:
        t.cancelled = True
        if t.task is not None and not t.task.done():
            t.task.cancel()
        else:
            self.release(t)
        t.granted.set()  # wake a waiter so it notices the cancellation

    # ── views (counts only, no identifiers of others) ───────────────────────
    def job_state(self, client: str, job: str) -> dict:
        key = (client, job)
        active = sum(1 for t in self._active if t.job == key)
        order = grant_order(self._waiting, self._last_kind, self._owner_served)
        waiting = [i for i, t in enumerate(order) if t.job == key]
        if self._is_cancelled_job(key):
            state, ahead = "cancelled", None
        elif active:
            state, ahead = "running", 0
        elif waiting:
            state, ahead = "waiting", waiting[0] + len(self._active)
        else:
            state, ahead = "idle", None
        return {"state": state, "ahead": ahead, "active": active,
                "waiting": len(waiting)}

    def snapshot(self) -> dict:
        by_kind_active = Counter(t.kind for t in self._active)
        by_kind_waiting = Counter(t.kind for t in self._waiting)
        oldest = min((t.enqueued_at for t in self._waiting), default=None)
        return {
            "slots": self.slots,
            "active": len(self._active),
            "waiting": len(self._waiting),
            "active_by_kind": {k: by_kind_active.get(k, 0) for k in KINDS},
            "waiting_by_kind": {k: by_kind_waiting.get(k, 0) for k in KINDS},
            "owners_waiting": len({t.owner for t in self._waiting}),
            "oldest_wait_seconds": (round(time.monotonic() - oldest, 1)
                                    if oldest is not None else 0.0),
            "max_waiting": self.max_waiting,
            "max_waiting_per_owner": self.max_waiting_per_owner,
        }
