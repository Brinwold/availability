"""Per-IP token buckets: the thing standing between a script and the registries.

The limit exists to protect the registries, not to monetise anything, so it is
deliberately generous for a person and boring for a bot: 20 names of burst,
10 names a minute after that, one token per name. A human comparing candidates
never notices it; a loop tops out at ~600 names an hour per IP.

In-memory on purpose: the plan is one Railway instance for v1, so a shared
store would be a distributed-systems answer to a single-process question. A
restart resets every bucket -- that is documented, and it costs an abuser 20
names.

Idle buckets are pruned so a scan across many source IPs cannot grow the dict
without bound.
"""

from __future__ import annotations

import math
import threading
import time

#: Prune idle buckets every N admissions.
PRUNE_EVERY = 256

#: A bucket untouched for this long (or long enough to be full again) is gone.
IDLE_SECONDS = 60 * 60


class RateLimiter:
    """``take(key, cost)`` -> ``None`` when allowed, else seconds to wait."""

    def __init__(self, capacity=20, refill_per_min=10, clock=time.monotonic,
                 idle_seconds=IDLE_SECONDS):
        self.capacity = max(1, int(capacity))
        self.refill_per_second = max(0.0, float(refill_per_min)) / 60.0
        self.clock = clock
        self.idle_seconds = idle_seconds
        self._buckets = {}
        self._lock = threading.Lock()
        self._takes = 0

    # -- the contract ------------------------------------------------------

    def take(self, key, cost=1):
        """Spend ``cost`` tokens for ``key``.

        Returns ``None`` when the request may proceed, otherwise the number of
        whole seconds until the request would fit (always >= 1, ready for a
        ``Retry-After`` header).
        """
        cost = max(1, int(cost))
        now = self.clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.capacity), now))
            tokens = min(float(self.capacity),
                         tokens + max(0.0, now - last) * self.refill_per_second)
            if tokens >= cost:
                self._buckets[key] = (tokens - cost, now)
                allowed = None
            else:
                self._buckets[key] = (tokens, now)
                allowed = self._seconds_until(cost - tokens)
            self._takes += 1
            due = self._takes % PRUNE_EVERY == 0
        if due:
            self.prune()
        return allowed

    def retry_after(self, cost=1, key=None):
        """Seconds until ``cost`` tokens would be available (for headers/tests)."""
        with self._lock:
            tokens = self._buckets.get(key, (float(self.capacity), 0.0))[0]
        return 0 if tokens >= cost else self._seconds_until(cost - tokens)

    # -- housekeeping ------------------------------------------------------

    def _seconds_until(self, missing):
        if self.refill_per_second <= 0:
            # No refill configured: the bucket is a hard cap. A minute is a
            # truthful "ask again later" that does not pretend it will clear.
            return 60
        return max(1, math.ceil(missing / self.refill_per_second))

    def prune(self, now=None):
        """Drop buckets that cannot be usefully stale yet."""
        now = self.clock() if now is None else float(now)
        keep = self.capacity / self.refill_per_second if self.refill_per_second else self.idle_seconds
        horizon = min(self.idle_seconds, max(keep, 60.0))
        with self._lock:
            for key in [k for k, (_, last) in self._buckets.items()
                        if now - last > horizon]:
                del self._buckets[key]

    def __len__(self):
        with self._lock:
            return len(self._buckets)
