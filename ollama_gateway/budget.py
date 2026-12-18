"""Memory budget for request bodies held by the gateway.

Every model call keeps its request body in RAM from the moment it is read
until the call ends (inbound -> queued -> active -> grace).  Per-request
limits alone do not bound the sum (e.g. 200 queued bodies of 8 MiB), so
every request takes a ``Lease`` *before* its body is read:

* the lease counts the request (``max_requests``: inbound + queued + active);
* bytes are reserved up front from ``Content-Length`` or, for chunked
  bodies, chunk by chunk before each chunk is kept;
* if the total would exceed ``max_bytes`` the request is refused (429)
  instead of growing the process towards an OOM kill;
* ``Lease.release()`` is idempotent and is called on every path (error,
  disconnect, timeout, cancellation, success).

Only one event loop touches the budget, so no locks are needed.
"""

from __future__ import annotations

from typing import Optional


class BudgetExceeded(Exception):
    def __init__(self, scope: str):
        super().__init__(scope)
        self.scope = scope  # "requests" | "bytes"


class Lease:
    __slots__ = ("_budget", "bytes", "released")

    def __init__(self, budget: "MemoryBudget"):
        self._budget = budget
        self.bytes = 0
        self.released = False

    def grow(self, n: int) -> None:
        """Reserve ``n`` more bytes or raise ``BudgetExceeded``."""
        if n <= 0 or self.released:
            return
        b = self._budget
        if b.bytes_used + n > b.max_bytes:
            b.rejected += 1
            raise BudgetExceeded("bytes")
        b.bytes_used += n
        self.bytes += n

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        b = self._budget
        b.bytes_used -= self.bytes
        b.requests -= 1
        self.bytes = 0


class MemoryBudget:
    def __init__(self, max_bytes: int, max_requests: int):
        self.max_bytes = int(max_bytes)
        self.max_requests = int(max_requests)
        self.bytes_used = 0
        self.requests = 0
        self.rejected = 0

    def acquire(self, initial_bytes: Optional[int] = None) -> Lease:
        if self.requests >= self.max_requests:
            self.rejected += 1
            raise BudgetExceeded("requests")
        lease = Lease(self)
        self.requests += 1
        try:
            if initial_bytes:
                lease.grow(initial_bytes)
        except BudgetExceeded:
            lease.release()
            raise
        return lease

    def snapshot(self) -> dict:
        return {"requests": self.requests, "max_requests": self.max_requests,
                "bytes": self.bytes_used, "max_bytes": self.max_bytes,
                "rejected": self.rejected}
