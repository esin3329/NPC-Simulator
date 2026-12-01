"""Limits for the v2 routes that use CPU (design-v2.md 2.5).

Rate limits are per browser session. A client can get a new session at any time, so the
process-wide cap on concurrent CPU tasks is the real protection. One session holds at most
one of those slots. All of this lives in this process, which phase 1 assumes is the only
one.
"""

import logging
import math
import os
import threading
import time
from collections.abc import Callable


logger = logging.getLogger("npc_simulator")

CPU_RETRY_AFTER_SECONDS = 2
_MAX_TRACKED_SESSIONS = 10_000
# bucket -> (environment variable, default calls, window in seconds)
RATE_DEFAULTS = {
    "validate": ("V2_VALIDATE_PER_MINUTE", 30, 60),
    "imports": ("V2_IMPORTS_PER_HOUR", 10, 3600),
    "world_spec": ("V2_WORLD_SPEC_PER_MINUTE", 10, 60),
    "exports": ("V2_EXPORTS_PER_HOUR", 30, 3600),
    # GETs that have to compute a report. High enough to open every NPC of a full project
    # one after another, as the dashboard's export preview does.
    "reports": ("V2_REPORT_COMPUTES_PER_MINUTE", 120, 60),
}
DEFAULT_MAX_CPU_TASKS = 2
# An import body can be as large as its owner's total and is held in memory until the
# request ends, so only this many are in progress at once (one per session). The time limit
# keeps a stalled upload from holding its place.
DEFAULT_MAX_UPLOADS = 4
DEFAULT_UPLOAD_TIMEOUT_SECONDS = 120


def env_int(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("Ignoring invalid %s; using %s.", name, default)
        return default


class RateLimiter:
    """At most `limit` calls per key in any `window_seconds`."""

    def __init__(self, limit: int, window_seconds: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._calls: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _wait_locked(self, key: str, now: float) -> int | None:
        calls = [at for at in self._calls.get(key, []) if now - at < self.window_seconds]
        if calls:
            self._calls[key] = calls
        else:
            self._calls.pop(key, None)
        if len(calls) < self.limit:
            return None
        return max(1, math.ceil(self.window_seconds - (now - calls[0])))

    def retry_after(self, key: str) -> int | None:
        """Seconds to wait if the key is over its limit. Counts nothing."""
        with self._lock:
            return self._wait_locked(key, self._clock())

    def take(self, key: str) -> int | None:
        """Count a call, or return the seconds to wait."""
        with self._lock:
            now = self._clock()
            wait = self._wait_locked(key, now)
            if wait is None:
                self._calls.setdefault(key, []).append(now)
                if len(self._calls) > _MAX_TRACKED_SESSIONS:
                    self._calls.pop(next(iter(self._calls)))
            return wait


class OwnerSlots:
    """A process-wide number of slots, of which one session can hold only one at a time, so
    that its parallel requests cannot shut everyone else out."""

    def __init__(self, total: int) -> None:
        self.semaphore = threading.BoundedSemaphore(total)
        self._holders: set[str] = set()
        self._lock = threading.Lock()

    def acquire(self, owner: str) -> str | None:
        """None when a slot was taken. Otherwise why not: "owner" (this session already
        holds one) or "server" (all are taken)."""
        with self._lock:
            if owner in self._holders:
                return "owner"
            if not self.semaphore.acquire(blocking=False):
                return "server"
            self._holders.add(owner)
            return None

    def release(self, owner: str) -> None:
        with self._lock:
            self._holders.discard(owner)
            self.semaphore.release()


class V2Limits:
    def __init__(
        self,
        rates: dict[str, int] | None = None,
        max_cpu_tasks: int = DEFAULT_MAX_CPU_TASKS,
        clock: Callable[[], float] = time.monotonic,
        max_uploads: int = DEFAULT_MAX_UPLOADS,
        upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS,
    ) -> None:
        rates = rates or {}
        self.max_uploads = max_uploads
        self.upload_slots = OwnerSlots(max_uploads)
        self.upload_timeout = upload_timeout
        self.rates = {
            bucket: RateLimiter(rates.get(bucket, default), window, clock)
            for bucket, (_, default, window) in RATE_DEFAULTS.items()
        }
        self.max_cpu_tasks = max_cpu_tasks
        self.cpu_slots = OwnerSlots(max_cpu_tasks)
        self.cpu = self.cpu_slots.semaphore

    @classmethod
    def from_env(cls) -> "V2Limits":
        return cls(
            rates={bucket: env_int(name, default, 1) for bucket, (name, default, _) in RATE_DEFAULTS.items()},
            max_cpu_tasks=env_int("V2_MAX_CPU_TASKS", DEFAULT_MAX_CPU_TASKS, 1),
            max_uploads=env_int("V2_MAX_CONCURRENT_UPLOADS", DEFAULT_MAX_UPLOADS, 1),
            upload_timeout=env_int("V2_UPLOAD_TIMEOUT_SECONDS", DEFAULT_UPLOAD_TIMEOUT_SECONDS, 10),
        )
