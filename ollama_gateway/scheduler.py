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
    # waiting -> active -> (grace ->) done.  "grace": the call was aborted
    # while Ollama may still be generating; the slot stays taken until the
    # grace period ends and nothing (cancel, disconnect, release) shortens it.
    state: str = "waiting"

    @property
    def queue_wait(self) -> float:
        end = self.granted_at if self.granted_at is not None else time.monotonic()
        return max(0.0, end - self.enqueued_at)


@dataclass
class _Wait:
    """How long a job has waited: time with calls in the queue and none running."""
    total: float = 0.0
    since: Optional[float] = None       # waiting now, from this moment
    changed: float = 0.0


class FairScheduler:
    def __init__(self, slots: int = 1, max_waiting: int = 200,
                 max_waiting_per_owner: int = 20, cancelled_job_ttl: float = 600.0,
                 owner_ttl: float = 3600.0, max_cancelled_jobs: int = 10000):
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
        self.max_cancelled_jobs = max_cancelled_jobs
        self._cancelled_jobs: dict[tuple, float] = {}  # (client, job) -> expiry
        self._waits: dict[tuple, _Wait] = {}           # (client, job) -> waiting time
        # fairness memory is forgotten for owners idle longer than owner_ttl;
        # such an owner then counts as "never served", which is what a long
        # idle owner would get anyway (its stamp is older than everyone's)
        self.owner_ttl = owner_ttl
        self._owner_seen: dict = {}       # owner -> monotonic time of last grant
        self._grants_since_prune = 0

    # ── queue ───────────────────────────────────────────────────────────────
    def submit(self, client: str, owner: Optional[str], job: Optional[str],
               kind: str) -> Ticket:
        if kind not in KINDS:
            raise ValueError("kind")
        owner_key = (client, owner or "")
        if self.counters["submitted"] % 64 == 0:
            self._prune_cancelled()
            self._prune_waits()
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
        self._note_wait(t.job)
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
        """Give the place or slot back. Idempotent; no-op during grace."""
        if ticket.state in ("done", "grace"):
            return
        if ticket.state == "waiting":
            if ticket in self._waiting:
                self._waiting.remove(ticket)
        else:
            self._active.discard(ticket)
        ticket.state = "done"
        self._note_wait(ticket.job)
        self._dispatch()

    def release_after_grace(self, ticket: Ticket, grace: float) -> None:
        """Keep the slot for ``grace`` seconds, then release it.

        Used when an upstream call was aborted (or its fate is unknown) and
        Ollama may still be running the inference.  A heuristic, not a proof
        that the GPU is idle.
        """
        if ticket.state != "active" or grace <= 0:
            self.release(ticket)
            return
        ticket.state = "grace"
        self.counters["aborted_generations"] += 1

        def finish():
            self._active.discard(ticket)
            ticket.state = "done"
            self._note_wait(ticket.job)
            self._dispatch()

        asyncio.get_running_loop().call_later(grace, finish)

    def _dispatch(self) -> None:
        while len(self._active) < self.slots and self._waiting:
            nxt = next_waiter(self._waiting, self._last_kind, self._owner_served)
            self._waiting.remove(nxt)
            self._active.add(nxt)
            nxt.state = "active"
            nxt.granted_at = time.monotonic()
            self._last_kind = nxt.kind
            self._owner_served[nxt.owner] = next(self._stamp)
            self._owner_seen[nxt.owner] = nxt.granted_at
            self.counters["granted"] += 1
            nxt.granted.set()
            self._note_wait(nxt.job)
            self._grants_since_prune += 1
            if self._grants_since_prune >= 256:
                self._prune_owners()

    def _note_wait(self, job: Optional[tuple]) -> None:
        """Start or stop the waiting clock of ``job`` after a change of its calls."""
        if job is None:
            return
        now = time.monotonic()
        wait = self._waits.setdefault(job, _Wait())
        if wait.since is not None:
            wait.total += now - wait.since
        waiting = (any(t.job == job for t in self._waiting)
                   and not any(t.job == job for t in self._active))
        wait.since = now if waiting else None
        wait.changed = now

    def _waited(self, job: tuple) -> float:
        wait = self._waits.get(job)
        if wait is None:
            return 0.0
        return wait.total + (time.monotonic() - wait.since if wait.since is not None else 0.0)

    def _prune_waits(self) -> None:
        cutoff = time.monotonic() - self.owner_ttl
        busy = {t.job for t in self._waiting} | {t.job for t in self._active}
        for job in [j for j, w in self._waits.items() if w.changed < cutoff and j not in busy]:
            del self._waits[job]

    def _prune_owners(self) -> None:
        self._grants_since_prune = 0
        cutoff = time.monotonic() - self.owner_ttl
        busy = {t.owner for t in self._waiting} | {t.owner for t in self._active}
        for owner in [o for o, seen in self._owner_seen.items()
                      if seen < cutoff and o not in busy]:
            del self._owner_seen[owner]
            self._owner_served.pop(owner, None)

    def tracked(self) -> dict:
        """Sizes of internal maps (for tests and status)."""
        return {"owners": len(self._owner_served), "waits": len(self._waits),
                "cancelled_jobs": len(self._cancelled_jobs)}

    def set_slots(self, slots: int) -> None:
        self.slots = max(1, int(slots))
        self._dispatch()

    # ── cancellation ────────────────────────────────────────────────────────
    def cancel_job(self, client: str, job: str) -> int:
        """Cancel every waiting/active call of ``job`` of ``client``."""
        key = (client, job)
        if self.cancelled_job_ttl > 0:
            self._prune_cancelled()
            if len(self._cancelled_jobs) >= self.max_cancelled_jobs:
                # drop the tombstone that would expire first
                del self._cancelled_jobs[min(self._cancelled_jobs,
                                             key=self._cancelled_jobs.get)]
                self.counters["tombstones_evicted"] += 1
            self._cancelled_jobs[key] = time.monotonic() + self.cancelled_job_ttl
        hits = [t for t in list(self._waiting) + list(self._active)
                if t.job == key and t.state in ("waiting", "active") and not t.cancelled]
        for t in hits:
            self._cancel(t)
        self.counters["cancelled_by_api"] += len(hits)
        return len(hits)

    def _prune_cancelled(self) -> None:
        now = time.monotonic()
        for k in [k for k, exp in self._cancelled_jobs.items() if exp <= now]:
            del self._cancelled_jobs[k]

    def _is_cancelled_job(self, key: tuple) -> bool:
        exp = self._cancelled_jobs.get(key)
        if exp is not None and exp <= time.monotonic():
            del self._cancelled_jobs[key]
            return False
        return exp is not None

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
        active = sum(1 for t in self._active if t.job == key and t.state == "active")
        stopping = sum(1 for t in self._active if t.job == key and t.state == "grace")
        order = grant_order(self._waiting, self._last_kind, self._owner_served)
        waiting = [i for i, t in enumerate(order) if t.job == key]
        if self._is_cancelled_job(key):
            state, ahead = "cancelled", None
        elif active:
            state, ahead = "running", 0
        elif stopping:
            state, ahead = "stopping", None
        elif waiting:
            state, ahead = "waiting", waiting[0] + len(self._active)
        else:
            state, ahead = "idle", None
        return {"state": state, "ahead": ahead, "active": active,
                "waiting": len(waiting), "waited_ms": round(self._waited(key) * 1000)}

    def snapshot(self) -> dict:
        by_kind_active = Counter(t.kind for t in self._active)
        by_kind_waiting = Counter(t.kind for t in self._waiting)
        oldest = min((t.enqueued_at for t in self._waiting), default=None)
        return {
            "slots": self.slots,
            "active": len(self._active),
            "in_grace": sum(1 for t in self._active if t.state == "grace"),
            "waiting": len(self._waiting),
            "active_by_kind": {k: by_kind_active.get(k, 0) for k in KINDS},
            "waiting_by_kind": {k: by_kind_waiting.get(k, 0) for k in KINDS},
            "owners_waiting": len({t.owner for t in self._waiting}),
            "oldest_wait_seconds": (round(time.monotonic() - oldest, 1)
                                    if oldest is not None else 0.0),
            "max_waiting": self.max_waiting,
            "max_waiting_per_owner": self.max_waiting_per_owner,
        }
