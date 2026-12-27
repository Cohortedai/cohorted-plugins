"""Reconnect policy for the Cohorted.ai listener.

One copy of this file ships in each host package as scripts/reconnect.py (claude-code, codex,
antigravity and hermes). The four copies must stay byte-identical. The file uses the standard
library only, runs under system Python 3.9, and never imports the listener: errors are classified
by type name, attributes and the fixed listener message text.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import NamedTuple, Protocol

RETRY = "retry"
REACQUIRE = "reacquire"
BUSY = "busy"
STOP = "stop"

RECONNECTING_STATUS = "Reconnecting: listening resumes automatically."

BACKOFF_SECONDS = (5, 30, 120, 300)
MIN_ATTEMPT_GAP_SECONDS = 5
SLEEP_JUMP_SECONDS = 30
LEASE_TTL_SECONDS = 30
LEASE_BUSY_GRACE_SECONDS = 45
STEP_SECONDS = 1

# Exact texts from listener.py. "Listener lease could not be confirmed." is deliberately absent:
# a clock or fence mismatch is not transient, so it stops listening.
_HTTP_RETRY = re.compile(r"Cohorted\.ai request failed \(HTTP (?:429|5\d\d)\)\.")
_LEASE_RETRY = frozenset(
    ("Listener lease expired.", "Listener lease has insufficient time remaining.")
)


class Clock(Protocol):
    def wall(self) -> float: ...

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def wall(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class Decision(NamedTuple):
    action: str
    reason: str


def classify(error: BaseException) -> str:
    """Return RETRY, REACQUIRE, BUSY or STOP for an error raised by the listener.

    Stateless. Anything not recognised, including non-Refused exceptions, is STOP.
    """
    name = type(error).__name__
    if name == "LeaseConflict":
        return BUSY
    if name == "ListenerFailure":
        reason = getattr(error, "reason", None)
        if reason == "connection_failed":
            return RETRY
        if reason == "lease_lost":
            return REACQUIRE
        return STOP
    if name == "Refused":
        message = str(error)
        if _HTTP_RETRY.fullmatch(message) or message in _LEASE_RETRY:
            return RETRY
    return STOP


def failure_reason(error: BaseException) -> str:
    """Return the notice key: lease_busy, the ListenerFailure reason, or failed."""
    name = type(error).__name__
    if name == "LeaseConflict":
        return "lease_busy"
    if name == "ListenerFailure":
        reason = getattr(error, "reason", None)
        if isinstance(reason, str):
            return reason
    return "failed"


class Reconnector:
    """Tracks whether a reconnect is allowed and how long to wait before the next attempt.

    Call mark_ready() after the first ready of a listen, lease_confirmed() after every successful
    acquire or renew, and mark_healthy() after a successful acquire plus the first replay page.
    """

    def __init__(self, stopped: Callable[[], bool], clock: Clock | None = None) -> None:
        self._stopped = stopped
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._ready = False
        self._index = 0
        self._lease_wall: float | None = None
        self._last_attempt: float | None = None

    @property
    def ready(self) -> bool:
        return self._ready

    def mark_ready(self) -> None:
        self._ready = True

    def mark_healthy(self) -> None:
        self._index = 0

    def lease_confirmed(self) -> None:
        """Record the local wall time of a successful lease response (not server expiresAt)."""
        self._lease_wall = self._clock.wall()

    def decide(self, error: BaseException) -> Decision:
        reason = failure_reason(error)
        if not self._ready:
            return Decision(STOP, reason)
        kind = classify(error)
        if kind == BUSY:
            if self._lease_wall is not None and self._clock.wall() <= (
                self._lease_wall + LEASE_TTL_SECONDS + LEASE_BUSY_GRACE_SECONDS
            ):
                return Decision(RETRY, reason)
            return Decision(STOP, reason)
        return Decision(kind, reason)

    def reacquire_method(self) -> str:
        """RenewListener while our lease is unexpired on the local clock, else AcquireListener."""
        if self._lease_wall is not None and self._clock.wall() < (
            self._lease_wall + LEASE_TTL_SECONDS
        ):
            return "RenewListener"
        return "AcquireListener"

    def wait_before_attempt(self) -> bool:
        """Block until the next attempt is due. Return False if stop was requested, else True.

        Waits in steps of at most STEP_SECONDS and checks the stop callable on every step. A wall
        clock that ran more than SLEEP_JUMP_SECONDS ahead of the monotonic clock means the machine
        slept, so the attempt runs at once. Attempts stay at least MIN_ATTEMPT_GAP_SECONDS apart.
        """
        clock = self._clock
        now = clock.monotonic()
        scheduled = BACKOFF_SECONDS[min(self._index, len(BACKOFF_SECONDS) - 1)]
        self._index += 1
        floor = now if self._last_attempt is None else self._last_attempt + MIN_ATTEMPT_GAP_SECONDS
        due = max(now + scheduled, floor)
        wall_start = clock.wall()
        while not self._stopped():
            current = clock.monotonic()
            if current >= due:
                break
            if current >= floor and (
                (clock.wall() - wall_start) - (current - now) > SLEEP_JUMP_SECONDS
            ):
                break
            clock.sleep(min(STEP_SECONDS, due - current))
        if self._stopped():
            return False
        self._last_attempt = clock.monotonic()
        return True
