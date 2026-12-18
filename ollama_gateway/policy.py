"""Fair ordering of requests that wait for an LLM slot (one GPU).

Shared by ``llm_scheduler.LLMScheduler`` (in-process queue of
Interpres-Atom v1) and ``ollama_gateway.scheduler.FairScheduler`` (the
gateway queue for every module), so both use one policy:

* text and document requests alternate when both are waiting, so a short
  text never waits behind a whole document and documents are not starved by
  a stream of short texts;
* within one kind, the owner that was served least recently goes first, so
  one user with several jobs cannot crowd out others;
* otherwise first come, first served.

This module has no dependencies so it can be imported from anywhere.
"""

from __future__ import annotations

import itertools
from typing import Hashable, Iterable, Optional, Protocol, TypeVar

KIND_TEXT = "text"
KIND_FILE = "file"
KINDS = (KIND_TEXT, KIND_FILE)


class Waiter(Protocol):
    owner: Hashable
    kind: str
    seq: int


W = TypeVar("W", bound=Waiter)


def grant_order(waiting: Iterable[W], last_kind: Optional[str],
                owner_served: dict) -> list[W]:
    """Waiters in the order they would be served from now on.

    ``last_kind`` is the kind of the request granted last; ``owner_served``
    maps owner -> a monotonically increasing stamp of its last grant (owners
    never served count as 0).  Successive grants are simulated, so a
    position computed from this list matches real behaviour.
    """
    pending = list(waiting)
    served = dict(owner_served)
    tick = itertools.count(10**12)
    order: list[W] = []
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


def next_waiter(waiting: Iterable[W], last_kind: Optional[str],
                owner_served: dict) -> Optional[W]:
    """The waiter to grant next (same rule as ``grant_order``, O(n))."""
    pending = list(waiting)
    if not pending:
        return None
    kinds = {w.kind for w in pending}
    pool = pending
    if last_kind in kinds and len(kinds) > 1:
        pool = [w for w in pending if w.kind != last_kind]
    return min(pool, key=lambda w: (owner_served.get(w.owner, 0), w.seq))
