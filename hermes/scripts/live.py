"""Foreground Cohorted.ai availability and one locally verified delivery receipt."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import secrets
import signal
import stat
import sys
import threading
import time
from contextlib import suppress
from http import HTTPStatus
from pathlib import Path

if __package__:
    from . import doorbell, listener, reconnect
else:
    import doorbell
    import listener
    import reconnect

HOST = "cohorted-ai-staging.vercel.app"
ENDPOINT = listener.Endpoint(f"https://{HOST}", HOST, 443, True)
MCP_URL = ENDPOINT.origin + "/mcp"
TENANT = re.compile(f"{listener.UUID}/{listener.UUID}")
REFERENCE = re.compile(r"[A-Za-z0-9_-]{98}==")
GENERATION = re.compile(r"[0-9a-f]{32}")
MAX_RUN_SECONDS = 3600
# No iteration starts this close to the run limit: renew 3 s + long poll 7 s + 5 s slack.
RUN_END_MARGIN = 15
RECEIPT_SECONDS = 120
WAIT_SECONDS = 5
FENCE_MARGIN = 10
START_FENCE_MARGIN = 17  # 0.4.1's margin before the first replay of a run
# 0.4.1's renewal limits: 3 s in the loop, 8 s at the start.
RENEW_SECONDS = 3
START_RENEW_SECONDS = 8
INITIAL_REPLAY_TIMEOUT = 12
FETCH_SECONDS = 3
PIPE_MAX = 2048
# A silent Realtime may hold the channel join, and so a stop, for no longer than this (B8-14).
JOIN_SECONDS = 8.0
PACE_STEP_SECONDS = 1
# A wait this short may be too small to move a large clock value, so it counts as passed.
PACE_SLACK_SECONDS = 0.001
MAX_GENERATION_RESETS = 3
# C26.2: a renewal failed and under 4 s of lease are left, so no replay fits (the hold must end
# 3 s before the lease does).
END_SECONDS = 4
HOLD_MARGIN_SECONDS = 3
SIGNAL_FALLBACK_LIMIT = 2  # C24.3
# C34.1: every replay and fetch asks for this message version, and pages and saved messages are
# checked with it. The server gives each read what it allows at that moment: it cuts the version
# to 1 while input wake is off. The version of the last lease answer is not used: it may be old
# (a saved fence) or change during a push lease, and a read with 1 passes over "input needed"
# messages for good.
READ_VERSION = listener.INPUT_WAKE_VERSION
MAX_RETRY_AFTER_SECONDS = 300  # C26.6
ACQUIRE_SPACING_SECONDS = 25  # C27.2
RELEASE_GAP_SECONDS = 2  # C26.1: past the old lease's end when the release did not arrive
RELEASE_SLACK_SECONDS = 0.5
PLAIN_LEFT_SECONDS = doorbell.PLAIN_LEASE_SECONDS - 1  # the most a plain lease has left
# B8-25: the safety check in push mode, and the heartbeat (a silent drop is found in 15 s).
SAFETY_SECONDS = 60
SAFETY_JITTER_SECONDS = 5
HEARTBEAT_SECONDS = 10.0
HEARTBEAT_REPLY_SECONDS = 5.0


def enrolled(root: Path, tenant: str) -> tuple[Path, Path]:
    if not TENANT.fullmatch(tenant):
        raise listener.ListenerFailure("tenant_config")
    directory, key = listener.hosted_enrollment(root, ENDPOINT, tenant)
    return directory / "foreground", key


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def enrollment_current(root: Path, tenant: str, key: Path, identity: os.stat_result) -> bool:
    try:
        _, current = enrolled(root, tenant)
        return current == key and _identity(current.lstat()) == _identity(identity)
    except (OSError, listener.Refused):
        return False


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(listener.read_private(path, 2048))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, RecursionError, listener.Refused):
        return None


def _active_owner(directory: Path) -> bool:
    try:
        listener.require_private_directories(directory)
        with os.fdopen(listener.open_nofollow(directory / "lock", os.O_RDONLY), "rb") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or not listener.private_file(info):
                return False
            try:
                listener.lock_file(lock.fileno())
            except BlockingIOError:
                return True
            # Free the probe lock before the file closes: a late Windows unlock would make the
            # real owner see "busy".
            listener.unlock_file(lock.fileno())
    except (OSError, listener.Refused):
        pass
    return False


def _valid_scope(record: dict | None, tenant: str) -> bool:
    return bool(
        record
        and record.get("origin") == ENDPOINT.origin
        and record.get("tenant") == tenant
        and isinstance(record.get("generation"), str)
        and GENERATION.fullmatch(record["generation"])
        and type(record.get("deadline")) in (int, float)
        and time.monotonic() < record["deadline"] <= time.monotonic() + MAX_RUN_SECONDS
    )


def _confirmed(directory: Path, tenant: str, identity: tuple[int, ...]) -> tuple[str, dict | None]:
    if not _active_owner(directory):
        return "stopped", None
    active = _read(directory / "active.json")
    if not _valid_scope(active, tenant) or active.get("enrollment") != list(identity):
        return "stopped", None
    phase = active.get("state")
    return (phase, active) if phase in {"starting", "ready", "reconnecting"} else ("stopped", None)


def lookup(root: Path, tenant: str, *, receipt: bool = False) -> str | dict | None:
    directory, key = enrolled(root, tenant)
    info = key.lstat()
    if not stat.S_ISREG(info.st_mode) or not listener.private_file(info):
        raise listener.ListenerFailure("key_unreadable")
    identity = _identity(info)
    phase, active = _confirmed(directory, tenant, identity)
    if not receipt:
        return phase
    if phase != "ready":
        return None
    notice = _read(directory / "receipt.json")
    if (
        not _valid_scope(notice, tenant)
        or notice["generation"] != active["generation"]
        or not isinstance(notice.get("reference"), str)
        or not REFERENCE.fullmatch(notice["reference"])
        or not enrollment_current(root, tenant, key, info)
    ):
        return None
    current_phase, current = _confirmed(directory, tenant, identity)
    if current_phase != "ready" or current["generation"] != notice["generation"]:
        return None
    return {"workspace": tenant.split("/", 1)[0], "reference": notice["reference"]}


def status(root: Path, tenant: str) -> str:
    try:
        return str(lookup(root, tenant))
    except (OSError, listener.Refused):
        return "not enrolled"


def _clock() -> float:
    """The monotonic clock, read at call time (C22.5)."""
    return time.monotonic()


def _pause(seconds: float, stopped) -> bool:
    """Wait in slices of at most 1 s. False as soon as stop is asked for (C22.5)."""
    return doorbell.stoppable_wait(
        seconds, stopped, clock=_clock, sleep=lambda step: time.sleep(step)
    )


class _LocalExpiry(listener.ListenerFailure):
    """A lease that passed on the local clock before ready: the 0.4.1 `lease_lost` stop, but the
    fence is kept, so the release still runs and no drop happens (C18.10).
    """


def _lease_ended(push) -> None:
    """The lease's own deadline passed on the local clock (C18.10). After ready the fence is kept
    for a renewal, the channel closes as planned, and the run retries (RETRY). Before ready it is
    lost, as in 0.4.1.
    """
    if not push.policy.ready:
        raise _LocalExpiry("lease_lost")
    push.link.expire()
    push.close_channel()
    raise listener.Refused("Listener lease expired.")


def _check_scope(current, deadline: float, push=None) -> None:
    """Stop and run checks. With `push`, `deadline` is the lease's own deadline (C22.6)."""
    if not current():
        raise listener.ListenerFailure("access_denied")
    if time.monotonic() >= deadline:
        if push is None:
            raise listener.ListenerFailure("lease_lost")
        _lease_ended(push)


def _gate(current, max_deadline: float, seconds: float) -> None:
    """Before a doorbell call: the run's end is the only stop. 0.4.1 sent an acquire or a renewal
    with less than its usual budget left (its timeout was the time left, `_bounded_timeout`), so
    the call goes on here too. `seconds` is the doorbell's budget for that call (C22.6, risk b).
    """
    del seconds  # the doorbell sets the budget; the run's end is checked here, as 0.4.1 does
    _check_scope(current, max_deadline)


def _bounded_timeout(timeout: int, deadline: float, push=None) -> float:
    remaining = min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        if push is None:
            raise listener.ListenerFailure("lease_lost")
        _lease_ended(push)
    return remaining


class _Push:
    """The lease and push state of one run (plan 5.2, B8-1 to B8-27). `link` decides when to renew,
    open or replay and makes no call. The host does every call and reports each result to it.
    """

    def __init__(self, policy, directory: Path, params: dict) -> None:
        self.policy = policy
        self.params = params
        self.link = doorbell.PushLink(clock=_clock)
        self.channel = None
        self.fence_path = directory / "fence.json"
        # shortcut: no doorbell.log on Windows; doorbell.py stays byte-identical (user froze the
        # other packages). Add a Windows branch to doorbell._append_diagnostic when all may change.
        self.sink = (
            (lambda _line: None)
            if listener.WINDOWS
            else doorbell.diagnostic_sink(directory / "doorbell.log")
        )
        self.saved = doorbell.load_fence(self.fence_path)
        self.generation_resets = 0
        self.more = False  # the last replay page was full, so more messages wait on the server
        self.waits = 0
        self.reconnecting = False
        self.shown_ready = False  # this session has said "ready", so the record may be rewritten
        self.announce = lambda phase: None
        self.record_ready = lambda: None
        self.run_end = float("inf")  # the run's own end; a replay's time limit stops there
        self.unrenewed = False  # an acquired lease that no renewal has touched yet (C24.1)
        # A renewal that failed while the lease was live (B8-24).
        self.failure = None  # its error, until a good renewal or a new lease
        self.failures = 0  # the step of the next retry: 5, 30, 120, then 300 s
        self.retry_at = None  # no renewal before this time (R-6); `inf`: none on this lease
        self.hold_until = None  # R-4: the server asked for no lease call before this time
        self.called_at = 0.0  # the last renewal call
        # C26.3: after a 409 whose renewal failed, the held fence is polled until `acquire_at`.
        self.unconfirmed = False
        self.acquire_at = 0.0
        self.held_tries = 0
        # C24.2 and C24.3: the signal call.
        self.plain_only = False  # use `CohortedRenewListener` until one works
        self.signal_unanswered = False  # a signal call got no answer; the next call tells
        self.fallbacks = 0
        # B8-25: when the next safety replay is due, and the last replay sent (C26.2).
        self.safety_at = None
        self.rng = random.Random()  # noqa: S311 - jitter, not security
        self.replay_sent = None
        self.follow_until = None  # B8-31 rev 31: the end of the follow window
        self.ring_owed = False  # a ring the window took, with no read sent since

    def settled(self) -> None:
        """No renewal failure is open any more: a good renewal, or the lease is gone."""
        self.failure = self.retry_at = None
        self.failures = 0
        self.unconfirmed = self.unrenewed = False

    def sync(self) -> None:
        """Keep `params["fence"]` equal to the fence the link holds."""
        if self.link.fence is None:
            self.params.pop("fence", None)
        else:
            self.params["fence"] = self.link.fence

    def confirmed(self) -> None:
        self.policy.lease_confirmed()

    def close_channel(self) -> None:
        """A planned close (B8-8): the socket is closed and no backoff starts."""
        channel, self.channel = self.channel, None
        if channel is not None:
            channel.close()
        self.link.channel_closed_cleanly()

    def waiting(self) -> None:
        """Shown before a planned wait, but only after ready (B8-5 point 7, C20.1)."""
        self.waits += 1
        if self.policy.ready:
            self.shown_ready = False
            self.reconnecting = True
            self.announce("reconnecting")

    def ready_again(self) -> None:
        """The status returns to ready at the next good replay or wake (R21.3)."""
        if self.reconnecting:
            self.reconnecting = False
            self.announce("ready")


class _Attempt:
    """What one attempt has done so far."""

    def __init__(self) -> None:
        self.replayed = False  # the session's first replay is done
        self.read = False  # a page was read since the attempt began or since its last new lease


def drop_lease(push) -> None:
    """A server refusal ended the lease (B8-16): close the channel, drop the fence, forget it."""
    push.close_channel()
    push.link.drop()
    push.settled()
    push.sync()
    doorbell.forget_fence(push.fence_path)


def _fence_refused(error, max_deadline: float) -> bool:
    """The server said the held lease is lost. The run's end and a lease that passed on the local
    clock show the same reason, and neither is a refusal.
    """
    return (
        isinstance(error, listener.ListenerFailure)
        and error.reason == "lease_lost"
        and not isinstance(error, _LocalExpiry)
        and time.monotonic() < max_deadline
    )


def release_lease(client, params: dict) -> bool:
    """True when the release reached the server: any HTTP answer but 429 or 5xx (C20.5)."""
    try:
        client.request("ReleaseListener", params, timeout=1)
    except listener.Refused as error:
        return reconnect.classify(error) != reconnect.RETRY
    except (ValueError, RecursionError):
        return True
    except (OSError, TypeError):
        return False
    return True


def _stop_wait(seconds: float, current, max_deadline: float) -> None:
    """A planned wait, cut at the run's end. A stop ends the listen at once."""
    seconds = min(seconds, max_deadline - time.monotonic())
    if not _pause(max(0.0, seconds), lambda: not current()):
        raise listener.ListenerFailure("access_denied")


def _acquire(client, push, max_deadline: float, current) -> None:
    """`CohortedAcquireListener`, with no takeover. The fence is saved to `fence.json`; an OSError
    is ignored. C24.1: no renewal follows at once. The first one comes when 0.4.1 would send it.
    """
    push.close_channel()
    _gate(current, max_deadline, doorbell.ACQUIRE_SECONDS)
    found = doorbell.acquire(client.endpoint, client.credential, push.params["tenant"])
    push.link.took(found)
    push.settled()
    push.unrenewed = True  # `renewal_due` would say at once; only 0.4.1's time-left rule does
    push.hold_until = None
    push.held_tries = 0
    with suppress(OSError):
        doorbell.save_fence(push.fence_path, found.fence)
    push.confirmed()
    push.sync()


def _take_lease(client, push, state, max_deadline: float, current) -> None:
    """Get a live lease (B8-16, revision 23). With no fence, acquire. With a fence past its local
    time, or one saved by an earlier run (adopted once), acquire first too. A 409 means the lease
    may still be ours (a lost reply, or the second the server's lease outlives ours): the held
    fence is renewed once.

    - The server says that lease is lost: another listener holds it. The fence is dropped, and
      the 409 goes to the caller.
    - The renewal fails in a way worth another try: after ready, the error goes to the caller,
      or the held fence is polled while its long lease lasts (C26.3). Before ready a stop would
      end a new listen, so the next acquire waits on the 5, 30, 120, 300 s steps instead.

    No call is made while the server's `Retry-After` still runs (R-4).
    """
    while True:
        if push.hold_until is not None:
            left, push.hold_until = push.hold_until - time.monotonic(), None
            if left > 0:
                push.waiting()
                push.close_channel()
                _stop_wait(left, current, max_deadline)
        if push.link.fence is None and push.saved is not None:
            push.link.took(doorbell.Lease(push.saved, 0.0, READ_VERSION))
            push.saved = None
            push.sync()
        held = push.link.fence is not None
        try:
            _acquire(client, push, max_deadline, current)
        except doorbell.LeaseConflict as conflict:
            if not held:
                raise
            started = time.monotonic()
            try:
                if not _renew(client, push, state, max_deadline, current, START_RENEW_SECONDS):
                    raise listener.ListenerFailure("access_denied")
            except listener.Refused as error:
                if isinstance(error, listener.ListenerFailure) and error.reason == "lease_lost":
                    drop_lease(push)
                    raise conflict from None
                if reconnect.classify(error) != reconnect.RETRY:
                    raise
                if push.policy.ready:
                    if _poll_held(push, error, conflict.retry_after, started):
                        return
                    raise
                step = reconnect.BACKOFF_SECONDS[
                    min(push.held_tries, len(reconnect.BACKOFF_SECONDS) - 1)
                ]
                push.held_tries += 1
                push.close_channel()
                _stop_wait(max(step, _asked(error) or 0), current, max_deadline)
                continue
            _after_renewal(push)
        return


def _poll_held(push, error, seconds, started: float) -> bool:
    """C26.3: the acquire got 409 and the renewal of the held fence failed. When the server says
    its lease lasts longer than a plain one, replays with the held fence run meanwhile: they work
    if that lease is ours, and a 401 drops it. The local lease ends no later than the server's.
    No renewal is sent and nothing is released. The acquire is tried again 5, 30, 120, then
    300 s after each failure, never within 25 s of the last one, and not before a wait the server
    asked for.
    """
    if not seconds or seconds <= doorbell.PLAIN_LEASE_SECONDS:
        return False
    now = time.monotonic()
    end = started + seconds - 1
    if end - now < END_SECONDS:
        return False
    step = reconnect.BACKOFF_SECONDS[min(push.held_tries, len(reconnect.BACKOFF_SECONDS) - 1)]
    due = max(now + step, started + ACQUIRE_SPACING_SECONDS)
    asked = _asked(error)
    if asked is not None:
        push.hold_until = now + asked
        due = max(due, push.hold_until)
    push.link.deadline = end
    push.link.signal = None
    push.failure, push.failures = error, 1
    push.retry_at = float("inf")
    push.unconfirmed, push.acquire_at = True, due
    push.held_tries += 1
    return True


def _asked(error):
    """The `Retry-After` of a 429 or 503, at most 300 s, or None (C26.6)."""
    seconds = getattr(error, "retry_after", None)
    if getattr(error, "status", None) not in (429, 503) or not seconds:
        return None
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _long_lease(link) -> bool:
    """A push lease: it has a signal, or more time left than any plain lease. A channel event
    drops the signal while the server's lease stays long, so the time left counts too.
    """
    left = link.deadline - time.monotonic()
    return link.signal is not None or left > doorbell.PLAIN_LEASE_SECONDS


def _shorten(push, started: float) -> None:
    """B8-27: a plain renewal on a push lease got no good answer. The server may have taken it,
    and so may now hold a 30 s lease, and it sends no alert once that ends. So the local lease
    ends no later than that, the signal goes, and the loop polls with the held fence. The status
    record is rewritten with the new end, as 0.4.1 writes it.
    """
    push.link.deadline = min(push.link.deadline, started + doorbell.PLAIN_LEASE_SECONDS - 1)
    push.link.signal = None
    push.close_channel()
    if push.shown_ready and not push.reconnecting:
        push.record_ready()


def _plain_call(client, push, seconds: float, long_lease: bool):
    """`CohortedRenewListener`. B8-27 applies when it was sent on a push lease."""
    started = time.monotonic()
    try:
        return doorbell.renew_listener(
            client.endpoint,
            client.credential,
            push.params["tenant"],
            fence=push.link.fence,
            seconds=seconds,
        )
    except listener.Refused as error:
        if long_lease and reconnect.classify(error) == reconnect.RETRY:
            _shorten(push, started)
        raise


def _count_fallback(push) -> None:
    """The signal call failed and the plain renewal then worked: the signal call is at fault."""
    push.fallbacks += 1
    if push.fallbacks >= SIGNAL_FALLBACK_LIMIT:
        push.link.probe.unsupported()


def _renew_plain(client, push, seconds: float):
    """The plain renewal, when the signal call is not to be used."""
    try:
        result = _plain_call(client, push, seconds, _long_lease(push.link))
    except listener.Refused:
        push.signal_unanswered = False  # the signal call alone is not shown to be at fault
        raise
    push.plain_only = False
    if push.signal_unanswered:
        push.signal_unanswered = False
        _count_fallback(push)
    return result


def _fall_back(client, push, seconds: float, error, long_lease: bool):
    """C24.2: the signal call failed with an answer that proves nothing, so the plain renewal
    decides in the same turn, as 0.4.1's renewal would. Only its answer can stop listening.
    """
    unsupported = isinstance(error, doorbell.SignalUnsupported)
    if unsupported:
        push.link.probe.unsupported()  # an older server: rest the signal call at once (B8-3)
    try:
        result = _plain_call(client, push, seconds, long_lease)
    except listener.Refused:
        push.plain_only = True  # one call per try from now on
        raise
    if not unsupported:
        _count_fallback(push)
    return result


def _confirm_wait(current, asked: list):
    """The wait `confirm_signal_refusal` asks for after a 429 or 503. The confirm never waits
    (B8-30 with B8-24): it ends undecided at once, so it never runs past the lease or the run's
    end and never holds a message back. The next try is a B8-24 retry on the 5, 30, 120, 300 s
    steps (C31.1), or after `Retry-After`.
    """

    def wait(retry_after) -> bool:
        if current():
            asked.append(retry_after)
        return False

    return wait


def _confirm_undecided(retry_after):
    """A confirm that ended undecided: a failure worth another try, never a lost lease. It is
    handled as a 429 that carries the same `Retry-After` (R-4).
    """
    error = listener.ListenerFailure("connection_failed")
    error.retry_after, error.status = retry_after, HTTPStatus.TOO_MANY_REQUESTS
    return error


def _renew_with_signal(client, push, state, seconds: float, current):
    """One renewal through `CohortedRenewSignal` and what follows when it fails (C24.2). None:
    stop cut a confirm short.
    """
    link = push.link
    endpoint, credential = client.endpoint, client.credential
    tenant, fence = push.params["tenant"], link.fence
    long_lease = _long_lease(link)
    try:
        result = doorbell.renew_signal(
            endpoint,
            credential,
            tenant,
            fence=fence,
            cursor=state["cursor"],
            report=push.sink,
            seconds=seconds,
        )
    except doorbell.SignalCallRefused:
        started = time.monotonic()
        asked = []  # the Retry-After of a confirm answered with 429 or 503
        try:
            result = doorbell.confirm_signal_refusal(
                endpoint,
                credential,
                tenant,
                fence=fence,
                wait=_confirm_wait(current, asked),
                seconds=seconds,
            )
        except listener.Refused as error:
            if reconnect.classify(error) == reconnect.RETRY:
                push.plain_only = True
                if long_lease:
                    _shorten(push, started)
            raise
        if result is not None:
            link.probe.unsupported()  # a good confirm: the server has no signal method
        elif asked:
            push.plain_only = True
            if long_lease:
                _shorten(push, started)
            raise _confirm_undecided(asked[-1]) from None
        return result
    except listener.Refused as error:
        if (
            getattr(error, "status", None) == HTTPStatus.TOO_MANY_REQUESTS
            or _asked(error) is not None
        ):
            raise  # B8-21 and R-4: the server asked us to wait, so no second call now
        if isinstance(error, listener.ListenerFailure) and error.reason == "connection_failed":
            # No second call in this turn: a hung server would hold the loop twice.
            push.plain_only = push.signal_unanswered = True
            raise
        return _fall_back(client, push, seconds, error, long_lease)
    push.fallbacks = 0
    return result


def _renew(client, push, state, max_deadline: float, current, limit: float) -> bool:
    """One renewal with the held fence (B8-3, B8-4, C24.2). False when stop cut a confirm short.
    `limit` is 0.4.1's own: 3 s in the loop, 8 s at the start, cut by the run's end. With under
    1 s left no call is sent, and the renewal counts as a lost connection (C24.7, C24.10).
    """
    _gate(current, max_deadline, limit)
    seconds = min(limit, max_deadline - time.monotonic())
    if seconds < 1:
        raise listener.ListenerFailure("connection_failed")
    link = push.link
    push.called_at = time.monotonic()
    if push.plain_only or not link.probe.may_try():
        result = _renew_plain(client, push, seconds)
    else:
        result = _renew_with_signal(client, push, state, seconds, current)
        if result is None:
            return False
    if isinstance(result, doorbell.Renewal) and result.signal is None and not result.signal_invalid:
        # Flag off (H19): the plain lease keeps the 0.4.1 renewal timing.
        link.renewed(doorbell.Lease(*result[:3]))
        if result.behind:
            link.request_replay("behind")
    else:
        link.renewed(result)
    push.settled()
    push.hold_until = None
    push.held_tries = 0
    push.sync()
    push.confirmed()
    return True


def _after_renewal(push) -> None:
    """Channel handling after a renewal (B8-8): no signal closes the channel; a new signal is
    refreshed on the open channel, or the channel is reopened when the topic changed.
    """
    if push.channel is None or getattr(push.channel, "is_socket", False):
        return  # the server's own socket needs no token
    if push.link.signal is None:
        push.close_channel()
        return
    try:
        action = push.channel.refresh(push.link.signal)
    except listener.ListenerFailure:
        push.channel = None
        push.link.socket_failed()
        return
    if action == doorbell.REOPEN:
        push.close_channel()


def _renew_turn(
    client, push, state, path, max_deadline, current, limit: float, *, retry: bool = False
) -> bool:
    """Renew now. False when stop was asked for. With `retry` (a renewal due inside the loop), a
    failure that `_retry_later` keeps does not end the attempt: delivery goes on (B8-24).
    """
    # A lease that was live when the call started and passed while it was in flight (C18.10).
    live, held = push.link.lease_live(), push.link.deadline
    try:
        if not _renew(client, push, state, max_deadline, current, limit):
            return False
    except listener.Refused as error:
        if not retry or not _retry_later(push, error):
            raise
        return True
    listener.discard_unsupported(path, state, READ_VERSION)
    _after_renewal(push)
    if live and time.monotonic() >= held:
        _lease_ended(push)
    return True


def _retry_later(push, error) -> bool:
    """B8-24: a renewal failed on a live lease with an error worth another try. False: it is not
    one, or no lease is left (a 403 stops at once, R-3).

    The next try comes 5, 30, 120, then 300 s after each failure, and the last one early enough
    to end before the lease does, when that is still 5 s away (C26.3). A plain 30 s lease gets no
    second try (`_end_lease` follows). After a 429, or a 503 with `Retry-After`, no lease call is
    made for the time asked, or for the step when a 429 names none (R-4).
    """
    if reconnect.classify(error) != reconnect.RETRY:
        return False
    now = time.monotonic()
    link = push.link
    step = reconnect.BACKOFF_SECONDS[min(push.failures, len(reconnect.BACKOFF_SECONDS) - 1)]
    asked = _asked(error)
    due = now + step
    if asked is not None or getattr(error, "status", None) == HTTPStatus.TOO_MANY_REQUESTS:
        push.hold_until = now + (asked or step)
        due = max(push.hold_until, now + reconnect.MIN_ATTEMPT_GAP_SECONDS)
    else:
        last = link.deadline - RENEW_SECONDS - 1
        if now + reconnect.MIN_ATTEMPT_GAP_SECONDS <= last < due:
            due = last
    if not link.lease_live():
        return False
    plain = link.signal is None and link.deadline - now <= PLAIN_LEFT_SECONDS
    push.failure = error
    push.failures += 1
    push.unrenewed = False
    push.retry_at = float("inf") if plain else due
    return True


def _end_lease(client, push, max_deadline: float, current) -> None:
    """C26.1: a renewal failed, and the lease no longer covers a replay call. On return the
    caller takes a lease again.

    When the server answered it (a 5xx with no `Retry-After`), it can be reached: the lease is
    released, so a new one is taken at once. A release that did not reach it is followed by a
    wait past the old lease's end. After a lost connection, a timeout, a 429 or a `Retry-After`
    the error ends the attempt, as in 0.4.1. At the end of a lease polled after a 409 (C26.3),
    wait past that end too. Nothing here takes a lease over.
    """
    error = push.failure
    answered = getattr(error, "status", None) not in (None, HTTPStatus.TOO_MANY_REQUESTS)
    push.close_channel()
    if not push.unconfirmed:
        if not answered or _asked(error) is not None:
            if push.hold_until is not None:
                # The wait counts from the error, not from now.
                error.retry_after = max(0.0, push.hold_until - time.monotonic())
                error.status = getattr(error, "status", None) or HTTPStatus.TOO_MANY_REQUESTS
            push.settled()
            push.link.expire()
            raise error
        # A release is a lease call too (C26.4). When 5 s after the failed renewal call is at
        # most half a second away, wait for it. Otherwise the release goes at once (C26.1).
        gap = push.called_at + reconnect.MIN_ATTEMPT_GAP_SECONDS - time.monotonic()
        if 0 < gap <= RELEASE_SLACK_SECONDS:
            _stop_wait(gap, current, max_deadline)
        if release_lease(client, dict(push.params)):
            drop_lease(push)
            return
    push.waiting()
    _stop_wait(
        max(0.0, push.link.deadline + RELEASE_GAP_SECONDS - time.monotonic()),
        current,
        max_deadline,
    )
    push.link.expire()
    push.settled()


def _open_channel_if_due(client, push) -> None:
    """Open the doorbell channel when the link says it is due. A failure only starts a backoff."""
    if push.channel is not None or not push.link.socket_due():
        return
    try:
        push.channel = doorbell.open_alerts(
            push.link,
            client.endpoint,
            client.credential,
            push.params["tenant"],
            report=push.sink,
            join_seconds=JOIN_SECONDS,
            heartbeat_seconds=HEARTBEAT_SECONDS,
            heartbeat_reply_seconds=HEARTBEAT_REPLY_SECONDS,
        )
    except listener.ListenerFailure:
        push.link.socket_failed()
        return
    push.link.opened()


def _step(push, timeout: float):
    """One channel step. A failed channel is closed and backs off (B8-7); None means it failed."""
    try:
        return push.channel.step(timeout)
    except listener.ListenerFailure:
        push.channel = None
        push.link.socket_failed()
        return None


def _check_wall_jump(push, anchor) -> bool:
    """Mac sleep (B8-22): a wall-clock step the monotonic clock did not see closes the channel and
    ends the local lease, so it is taken again (acquire first). True when the Mac slept. The
    anchor is kept per run (C22.5).
    """
    wall, mono = time.time(), time.monotonic()
    slept = (wall - anchor[0]) - (mono - anchor[1]) > reconnect.SLEEP_JUMP_SECONDS
    if slept:
        push.close_channel()
        if push.link.fence is not None:
            push.link.expire()
            push.settled()
    anchor[0], anchor[1] = wall, mono
    return slept


def _waiting(state, push) -> bool:
    """A message waits for its fetch: one saved here, or one on the next replay page (B8-28)."""
    return bool(state["pending"]) or push.more


def _next_limit(state, attempt) -> int:
    """C29.3: the largest limit of any call the loop may make before it checks the hold again.
    That is one call: the session's first replay; else a fetch while a message is saved here (no
    channel is joined then); else the next replay page, which has no hold.
    """
    return FETCH_SECONDS if attempt.replayed and state["pending"] else INITIAL_REPLAY_TIMEOUT


def _renewal_due(push, state, attempt) -> bool:
    """Whether to renew the held lease now. Right after an acquire only 0.4.1's time-left rule
    renews (C24.1).

    A failed renewal waits for its retry time, whatever else holds (B8-24, R-6). B8-28: while a
    message waits, a renewal of any kind (scheduled, early after a channel event, or a retry) is
    held. B8-28a with C31.2: it runs once `now + max(M, L + R)` reaches the lease's end, where M
    is 0.4.1's margin (10 s in the loop, 17 s before the first replay), L the next call's limit
    and R the 3 s renewal limit. So the next call and then the renewal still fit in the lease,
    and it is never later than 0.4.1's rule. A held renewal is due as soon as no message waits.
    """
    if push.retry_at is not None and time.monotonic() < push.retry_at:
        return False
    margin = FENCE_MARGIN if attempt.replayed else START_FENCE_MARGIN  # 0.4.1's own two
    if _waiting(state, push):
        ahead = max(margin, _next_limit(state, attempt) + RENEW_SECONDS)
        if time.monotonic() + ahead < push.link.deadline:
            return False
        return push.retry_at is not None or push.unrenewed or push.link.renewal_due(ahead)
    if push.unrenewed:
        return time.monotonic() >= push.link.deadline - margin
    return push.retry_at is not None or push.link.renewal_due(FENCE_MARGIN)


def _safety_due(push) -> bool:
    """B8-25: in push mode, whether one replay is due because no other has run for about a
    minute. The loop asks only with no message waiting and after any due renewal.
    """
    return push.safety_at is not None and _clock() >= push.safety_at


def _window_room(push) -> int:
    """C26.2 and C33.2: the longest hold a read of the follow window may have now, so that it
    ends 3 s before the lease does. Under 1, no such read is sent.
    """
    return int(push.link.deadline - time.monotonic() - HOLD_MARGIN_SECONDS)


def _following(push) -> bool:
    """B8-31 rev 31: whether the follow window is open and the lease has room for its read."""
    return (
        push.follow_until is not None and _clock() < push.follow_until and _window_room(push) >= 1
    )


def _follow_due(push) -> bool:
    """Whether the next push replay is a "follow" read: the window is open, or it took a ring and
    no read has been sent since.
    """
    return _following(push) or (push.ring_owed and _window_room(push) >= 1)


def _page_had_messages(push, kind, events: int, limit: int) -> None:
    """B8-31 rev 31, the follow window: after a push read that returned a message, the loop reads
    as 0.4.1 polls, until 10 s pass with no new message. A message is then never held behind
    the 10 s spacing of the alerts. Each page with a message starts the 10 s again.

    A ring this page covers makes no replay of its own: one kept by the spacing is forgotten,
    and one already asked for counts as served by this page. So no empty ring replay follows,
    and none counts toward the 30 an hour.
    """
    link = push.link
    link.rings.forget()
    if kind is None and not _following(push):
        return  # polling outside a window: nothing to follow
    push.follow_until = _clock() + doorbell.RING_SPACING_SECONDS
    if events < limit and link.replay_due() == "ring":
        link.replayed("ring", events=events, limit=limit)


def _channel_turn(push, timeout: float) -> str:
    """One step of the open channel and what its events ask for: "", "renew" or "close". A channel
    that an event ends is closed. A ring inside the follow window asks for no replay of its own:
    the window's next read covers it (B8-31 rev 31).
    """
    events = _step(push, timeout)
    if events is None:
        return ""
    push.link.steady()
    if "ring" in events and _following(push):
        push.ring_owed = True
        events = [event for event in events if event != "ring"]
    action = push.link.events(events)
    if action:
        push.close_channel()
    return action


def _replay(client, path: Path, state: dict, push, wait: int, current, kind=None) -> bool:
    """One replay page (B8-10, B8-19). Returns True when a normal page was recorded.

    A generation reset with a cursor is saved and no page is recorded, at most three in a row
    (C19.7). Any other reset is refused, as in 0.4.1.
    """
    link = push.link
    free = listener.CAPACITY - len(state["pending"])
    limit = max(1, free)
    query = listener.delivery_params(push.params, READ_VERSION, limit=limit, waitSeconds=wait)
    if state["cursor"] is not None:
        query["cursor"] = state["cursor"]
    _check_scope(current, link.deadline, push)
    full = wait + 2 if wait else INITIAL_REPLAY_TIMEOUT
    full = min(full, max(push.run_end - time.monotonic(), 1))  # 0.4.1 stops it at the run's end
    if push.failure is not None and not wait:
        full = min(full, link.deadline - time.monotonic() - 1)  # C26.2: it ends inside the lease
    timeout = _bounded_timeout(full, link.deadline, push)
    push.replay_sent = time.monotonic()
    push.ring_owed = False  # this read covers every ring seen before it
    page = client.request("ReplayDeliveries", query, timeout=timeout)
    _check_scope(current, push.run_end)  # 0.4.1: a page that ends after the run is not recorded
    _check_scope(current, link.deadline, push)
    cursor = doorbell.generation_reset(page)
    if cursor is not None and push.generation_resets < MAX_GENERATION_RESETS:
        push.generation_resets += 1
        updated = {**state, "cursor": cursor, "pending": []}
        listener.save_state(path, updated)
        state.update(updated)
        if kind is not None:
            link.replayed(kind, events=0, limit=limit)
        return False
    if free:
        listener.record_page(path, state, page, limit, READ_VERSION)
    else:
        # Confirm replay before exposing saved pending events without advancing past them.
        if page.get("resetRequired") is not False or not listener.cursor_valid(page.get("cursor")):
            raise listener.ListenerFailure("failed")
        listener.sequences(page.get("events"), limit, READ_VERSION)
    push.generation_resets = 0
    push.more = len(page["events"]) == limit
    if kind is not None:
        link.replayed(kind, events=len(page["events"]), limit=limit)
    if page["events"]:
        _page_had_messages(push, kind, len(page["events"]), limit)
    # B8-25: every good replay, of any kind, starts the safety timer again.
    jitter = push.rng.uniform(-SAFETY_JITTER_SECONDS, SAFETY_JITTER_SECONDS)
    push.safety_at = _clock() + SAFETY_SECONDS + jitter
    return True


def _delivery_open(current, push, max_deadline: float, need: float = 0.0) -> bool:
    """B8-29: may a message still be fetched, marked done and woken? After the stop check, both
    the run end and the lease end must be ahead, by `need` seconds or more. False: the run is at
    its end, so the message stays pending for the next run. A lease end ends the attempt (C18.10).
    """
    if not current():
        raise listener.ListenerFailure("access_denied")
    now = time.monotonic()
    if now >= max_deadline or now + need > max_deadline:
        return False
    lease = push.link.deadline
    if now >= lease or now + need > lease:
        _lease_ended(push)
    return True


def _hand_over(send, *args) -> None:
    """Give a notice to the host. When `send` raises, the host may already have a wake, so the
    error is marked: the high-water mark then stays, as in 0.4.1, and no second card comes.
    """
    try:
        send(*args)
    except BaseException as error:
        error.wake_may_be_out = True
        raise


def _wake(path, push, scope, reference, current, max_deadline: float, notify) -> bool:
    """Write the receipt and send the wake. False: the wake did not reach the host."""
    if not _delivery_open(current, push, max_deadline):
        return False
    listener.save_state(
        path.parent / "receipt.json",
        {**scope, "deadline": time.monotonic() + RECEIPT_SECONDS, "reference": reference},
    )
    if push.reconnecting:
        # Reconnecting ends at this wake (R21.3). The host reads the receipt now, and gets
        # one only while the status record says ready: without this the message is lost.
        push.record_ready()
    if not _delivery_open(current, push, max_deadline):
        return False
    return notify("available") is not False  # False: the host could not read the receipt


def _handle_delivery(client, path, state, push, scope, checkpoint, current, notify, max_deadline):
    """Deliver the first waiting message and give the new high-water mark. None: the run reached
    its end first, and the message is still pending (B8-29).
    """
    pending = state["pending"]
    event = pending[0]
    sequence = int(event["sequence"])
    if sequence > checkpoint:
        # C28.3: no fetch in the last second, and its time limit ends at the earlier end.
        if not _delivery_open(current, push, max_deadline, need=1.0):
            return None
        result = client.request(
            "FetchDelivery",
            listener.delivery_params(push.params, READ_VERSION, sequence=event["sequence"]),
            timeout=_bounded_timeout(FETCH_SECONDS, min(push.link.deadline, max_deadline), push),
        )
        if not _delivery_open(current, push, max_deadline):
            return None
        available = listener.fetch_available(
            result, event, require_reference=event["kind"] != "canceled"
        )
        if available and not isinstance(result.get("task"), dict):
            raise listener.ListenerFailure("failed")
        # Commit a high-water mark before any terminal notice, including across restarts.
        mark = path.parent / "checkpoint.json"
        listener.save_state(mark, {"tenant": state["tenant"], "seq": sequence})
        if available and event["kind"] != "canceled":
            woken = may_be_out = False
            try:
                woken = _wake(path, push, scope, result["reference"], current, max_deadline, notify)
            except BaseException as error:
                may_be_out = getattr(error, "wake_may_be_out", False)
                raise
            finally:
                if not (woken or may_be_out):
                    # B8-29, C29.2: the wake is known not to have reached the host (the run's
                    # end, a slow save, a stop, an unread receipt). The mark goes back and the
                    # pending entry stays, so the message is sent again.
                    listener.save_state(mark, {"tenant": state["tenant"], "seq": checkpoint})
            if not woken:
                if not _delivery_open(current, push, max_deadline):
                    return None
                raise listener.ListenerFailure("connection_failed")
        checkpoint = sequence
    updated = {**state, "pending": pending[1:]}
    listener.save_state(path, updated)
    state.update(updated)
    return checkpoint


def _checkpoint(path: Path, tenant: str) -> int:
    stale_checkpoint = path.parent / "checkpoint.json"
    checkpoint = _read(stale_checkpoint)
    if checkpoint is None and not os.path.lexists(stale_checkpoint):
        checkpoint = {"tenant": tenant, "seq": 0}
    if (
        checkpoint is None
        or checkpoint.get("tenant") != tenant
        or type(checkpoint.get("seq")) is not int
        or not 0 <= checkpoint["seq"] <= 2**63 - 1
    ):
        raise listener.ListenerFailure("failed")
    return checkpoint["seq"]


def _before_first_page(client, path, state, push, attempt, max_deadline, current) -> None:
    """An attempt delivers first (B8-24): a renewal goes ahead of the first replay only when the
    lease no longer covers that call. A retry then renews its held lease at once with 3 s, as
    0.4.1 does; a lease just acquired waits for 0.4.1's time-left rule, with 8 s.
    """
    if push.link.deadline - time.monotonic() <= INITIAL_REPLAY_TIMEOUT + 1:
        retried = push.policy.ready and not push.unrenewed and push.retry_at is None
        limit = START_RENEW_SECONDS if push.unrenewed else RENEW_SECONDS
        if (retried or _renewal_due(push, state, attempt)) and not _renew_turn(
            client, push, state, path, max_deadline, current, limit
        ):
            raise listener.ListenerFailure("access_denied")
    listener.discard_unsupported(path, state, READ_VERSION)


def _new_lease(client, push, state, max_deadline: float, current) -> None:
    push.settled()
    _take_lease(client, push, state, max_deadline, current)
    # A fresh lease that has already passed on the local clock is refused (0.4.1).
    _check_scope(current, push.link.deadline, push)


def _session(  # noqa: PLR0912, PLR0915 (one bounded attempt of the Hermes loop)
    client, path, state, scope, max_deadline, current, notify, push, anchor
) -> None:
    """One lease attempt: take or keep a lease, replay, then deliver until the run limit
    (plan 5.7).
    """
    highest = _checkpoint(path, state["tenant"])
    _check_scope(current, max_deadline)
    attempt = _Attempt()
    link = push.link
    push.run_end = max_deadline
    push.shown_ready = False
    push.more = False  # known again from this session's first replay
    push.follow_until, push.ring_owed = None, False  # a window belongs to one attempt
    # H1: a Mac sleep is checked before this attempt chooses between the held lease and a new one.
    # The monotonic clock did not run in the sleep, so a lease the server has ended looks live.
    _check_wall_jump(push, anchor)
    if push.failure is not None and link.deadline - time.monotonic() < END_SECONDS:
        link.expire()  # what is left of that lease is too short for a replay
    held_over = link.lease_live()  # a lease kept from the attempt that failed
    if not held_over:
        _new_lease(client, push, state, max_deadline, current)
    _before_first_page(client, path, state, push, attempt, max_deadline, current)
    try:
        _replay(client, path, state, push, 0, current)
    except listener.ListenerFailure as error:
        # B8-32: the first replay with a lease held over says it is lost: the server ended it
        # during the fault. A new one is taken in this attempt, once, with no backoff step
        # first. An attempt that took its lease itself, or a refused renewal, ends as before.
        if not (held_over and _fence_refused(error, max_deadline)):
            raise
        drop_lease(push)
        _new_lease(client, push, state, max_deadline, current)
        _before_first_page(client, path, state, push, attempt, max_deadline, current)
        _replay(client, path, state, push, 0, current)
    if not state["pending"] and not push.unconfirmed:
        push.policy.mark_healthy()
    _check_scope(current, link.deadline, push)
    push.reconnecting = False  # 0.4.1: every session start publishes ready (H15, B8-23)
    push.announce("ready")
    push.shown_ready = True
    push.policy.mark_ready()
    attempt.replayed = attempt.read = True
    renew_soon = False
    while time.monotonic() + RUN_END_MARGIN < max_deadline:
        _check_scope(current, max_deadline)
        slept = _check_wall_jump(push, anchor)
        if push.unconfirmed and time.monotonic() >= push.acquire_at:
            push.settled()
            link.expire()  # try the acquire again (C26.3)
            slept = True
        ending = push.failure is not None and link.deadline - time.monotonic() < END_SECONDS
        if ending or (slept and link.fence is not None):
            if ending:
                _end_lease(client, push, max_deadline, current)
            if not link.lease_live():
                _take_lease(client, push, state, max_deadline, current)
                listener.discard_unsupported(path, state, READ_VERSION)
                if not push.reconnecting:
                    # The status record gets the new lease's end, or the next wake could not
                    # be read (H-C1). While Reconnecting, the wake or the next page writes it.
                    push.record_ready()
                    push.shown_ready = True
            push.more = False
            attempt.read = False  # the new lease reads a page first, with no hold (R-5)
            renew_soon = False
            continue
        renewed = _renewal_due(push, state, attempt) and (
            attempt.read
            or _waiting(state, push)
            or link.deadline - time.monotonic() <= INITIAL_REPLAY_TIMEOUT + 1
        )
        if renewed:
            if not _renew_turn(
                client, push, state, path, max_deadline, current, RENEW_SECONDS, retry=True
            ):
                raise listener.ListenerFailure("access_denied")
            renew_soon = False
        _check_scope(current, link.deadline, push)
        if renewed and push.failure is None and not push.reconnecting:
            push.record_ready()  # after every renewal, as 0.4.1 does (H-C1); no new notice
            push.shown_ready = True
        if push.channel is not None and link.rings.ignoring:
            push.close_channel()
        pending = state["pending"]
        if pending:
            # A message already waiting is delivered before any channel is opened (C23.2), so a
            # slow join never holds it back.
            delivered = _handle_delivery(
                client, path, state, push, scope, highest, current, notify, max_deadline
            )
            if delivered is None:
                push.waiting()  # 0.4.1 shows Reconnecting, then Expired (H15); no wait
                return  # the run's end: the message stays pending for the next run
            highest = delivered
            push.ready_again()
            push.shown_ready = not push.reconnecting
            if push.channel is not None:
                # Waiting messages must not starve the heartbeat (B8-14). The wake goes first.
                action = _channel_turn(push, 0.0)
                if action:
                    renew_soon = action == "renew"
            continue
        if not push.more and attempt.read:
            # A next page that waits is read first (C23.2): no slow join goes ahead of it.
            _open_channel_if_due(client, push)
        if push.channel is not None:
            action = _channel_turn(push, 0.0 if push.more or _follow_due(push) else 1.0)
            if action:
                renew_soon = action == "renew"
        pushing = push.channel is not None
        kind = link.replay_due() if pushing else None
        if pushing and kind is None:
            following = _follow_due(push)
            if not (following or _safety_due(push)) or _renewal_due(push, state, attempt):
                continue  # a due renewal goes ahead of the window's read and the safety check
            kind = "follow" if following else "safety"
        if renew_soon and push.retry_at is None and not push.more:
            # B8-18: renew as soon as the floor allows, with no held replay before it.
            if not _pause(PACE_STEP_SECONDS, lambda: not current()):
                raise listener.ListenerFailure("access_denied")
            continue
        # Push mode replays with waitSeconds=0 (B8-19), and so does a next page that is already
        # waiting and the first page of a new lease; the polling body keeps the 0.4.1 hold, and
        # so does a read of the follow window.
        held = _following(push) if kind == "follow" else not pushing
        hold = WAIT_SECONDS if held and not push.more and attempt.read else 0
        if kind == "follow" or (_following(push) and kind != "more"):
            # C33.2: in the window, at most one read a second, and no hold past the lease.
            since = PACE_STEP_SECONDS if push.replay_sent is None else _clock() - push.replay_sent
            if PACE_STEP_SECONDS - since > PACE_SLACK_SECONDS:
                if not _pause(PACE_STEP_SECONDS - since, lambda: not current()):
                    raise listener.ListenerFailure("access_denied")
                continue
            hold = max(0, min(hold, _window_room(push)))
        if push.failure is not None:
            # C26.2: no hold past the lease, no replay that does not fit, and one a second.
            left = link.deadline - time.monotonic()
            if left < END_SECONDS:
                continue  # `_end_lease` is next
            since = PACE_STEP_SECONDS if push.replay_sent is None else _clock() - push.replay_sent
            if since < PACE_STEP_SECONDS:
                if not _pause(PACE_STEP_SECONDS - since, lambda: not current()):
                    raise listener.ListenerFailure("access_denied")
                continue
            hold = max(0, min(hold, int(left - HOLD_MARGIN_SECONDS)))
        if _replay(client, path, state, push, hold, current, kind):
            attempt.read = True
            if not push.unconfirmed:
                push.policy.mark_healthy()  # a polled fence is no new acquire (C26.3)
            if not state["pending"]:
                push.ready_again()  # a waiting event keeps Reconnecting until its wake (R21.3)
                push.shown_ready = not push.reconnecting


def run(  # noqa: PLR0912, PLR0915 (one listen: attempts, waits and the stop order)
    client,
    path: Path,
    state: dict,
    identity: tuple[int, ...],
    current,
    notify,
    *,
    clock=None,
    resumed: bool = False,
) -> None:
    """Run only while the caller owns the canonical tenant lock and enrollment.

    A lost lease reconnects under reconnect.py (plan 5.2) once this listen has been ready. The
    `resumed` flag carries that ready state into a restarted worker. Every other failure raises
    as before. The run ends with "expired" at the run limit.
    """
    tenant = state["tenant"]
    active, receipt = (path.parent / name for name in ("active.json", "receipt.json"))
    max_deadline = time.monotonic() + MAX_RUN_SECONDS
    scope = {
        "origin": ENDPOINT.origin,
        "tenant": tenant,
        "generation": secrets.token_hex(16),
        "enrollment": identity,
    }
    params = {"tenant": tenant}
    policy = reconnect.Reconnector(lambda: not current(), clock)
    push = _Push(policy, path.parent, params)
    anchor = [time.time(), time.monotonic()]

    def record(phase: str) -> None:
        # `status` and `lookup(receipt=True)` read this record, and read it as "stopped" once its
        # deadline passes. Starting and reconnecting keep the run limit; ready keeps the end of
        # the lease held now (0.4.1).
        deadline = min(push.link.deadline, max_deadline) if phase == "ready" else max_deadline
        listener.save_state(active, {**scope, "state": phase, "deadline": deadline})

    def announce(phase: str) -> None:
        record(phase)
        if phase == "ready":
            _check_scope(current, max_deadline)
            _check_scope(current, push.link.deadline, push)
        notify(phase)

    push.announce = announce
    push.record_ready = lambda: record("ready")
    if resumed:
        policy.mark_ready()
        # The old worker's lease may still be held: allow the lease_busy grace from this restart.
        policy.lease_confirmed()
    try:
        listener.remove(receipt)
        if not current():
            raise listener.ListenerFailure("enrollment_required")
        listener.save_state(active, {**scope, "state": "starting", "deadline": max_deadline})
        notify("starting")
        while True:
            # Past the run limit every session fails, so a listen that was ready ends the run here.
            if policy.ready and time.monotonic() + RUN_END_MARGIN >= max_deadline:
                break
            try:
                _session(client, path, state, scope, max_deadline, current, notify, push, anchor)
                break
            except (listener.Refused, OSError, ValueError, TypeError, RecursionError) as error:
                started = time.monotonic()  # Retry-After counts from the error, not the attempt
                if (
                    isinstance(error, doorbell.LeaseConflict)
                    and error.retry_after is not None
                    and not push.link.conflict_waited
                    and policy.ready
                ):
                    # B8-5: a 409 with Retry-After is waited out once, only after ready (C20.1).
                    push.close_channel()
                    push.waiting()
                    # At most 300 s (C26.6): the other lease may last 18 minutes. After the wait
                    # one more acquire runs, and a second 409 goes to `decide`.
                    wait = min(error.retry_after, MAX_RETRY_AFTER_SECONDS)
                    if not _pause(wait, lambda: not current()):
                        raise listener.ListenerFailure("access_denied") from None
                    push.link.conflict_waited = True
                    continue
                if _fence_refused(error, max_deadline):
                    drop_lease(push)  # the run's end keeps the fence, so the release still runs
                if policy.decide(error).action == reconnect.STOP:
                    raise
                wait_seconds = _asked(error)  # at most 300 s (C26.6)
            push.close_channel()
            push.waiting()
            if not policy.wait_before_attempt():
                # Stop or enrollment removal during the wait: the same fixed text as a lost scope.
                raise listener.ListenerFailure("access_denied")
            if wait_seconds is not None:
                left = wait_seconds - (time.monotonic() - started)
                if not _pause(max(0.0, left), lambda: not current()):
                    raise listener.ListenerFailure("access_denied")
        # The loop ends cleanly RUN_END_MARGIN before the run limit; stops and failures raise.
        notify("expired")
    finally:
        # Fence locally before waiting on the best-effort network release (B8-20, C20.5).
        listener.remove(active)
        listener.remove(receipt)
        push.close_channel()
        if push.link.fence is not None and release_lease(client, dict(params)):
            doorbell.forget_fence(push.fence_path)
            push.link.drop()


def single_enrollment(root: Path) -> str | None:
    """Return the tenant when exactly one valid enrollment exists for ENDPOINT. Read-only: it
    checks the enrollment record and the key's file type, and never reads the key."""
    origin_hash = hashlib.sha256(ENDPOINT.origin.encode()).hexdigest()
    try:
        candidates = [path for path in (root / "origins" / origin_hash).iterdir()]
    except OSError:
        return None
    tenants = []
    for directory in candidates:
        try:
            if listener.is_link(directory) or not directory.is_dir():
                continue
            record = json.loads(listener.read_private(directory / "enrollment.json", 1024))
            key = (directory / "listener.key").lstat()
        except (OSError, listener.Refused, ValueError, TypeError, RecursionError):
            continue
        if not (
            isinstance(record, dict)
            and record.get("origin") == ENDPOINT.origin
            and isinstance(record.get("tenant"), str)
            and TENANT.fullmatch(record["tenant"])
            and directory.name == record["tenant"].replace("/", "-")
            and stat.S_ISREG(key.st_mode)
        ):
            continue
        tenants.append(record["tenant"])
    return tenants[0] if len(tenants) == 1 else None


def _interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


def host_run(root: Path, tenant: str, stopped, emit, *, resumed: bool = False) -> None:
    """Bridge fixed worker phases and exact private receipts to a bound local host."""
    try:
        directory, key = enrolled(root, tenant)
        identity = key.lstat()
        credential = listener.load_credential(key)

        def current() -> bool:
            return not stopped() and enrollment_current(root, tenant, key, identity)

        def observe(phase: str) -> bool:
            """False: the notice did not reach the host (B8-29)."""
            if not current():
                return False
            receipt = lookup(root, tenant, receipt=True) if phase == "available" else None
            if phase == "available" and receipt is None:
                return False
            _hand_over(emit, phase, receipt)
            return True

        with listener.open_state(directory, tenant) as (path, state):
            run(
                listener.A2AClient(credential, ENDPOINT),
                path,
                state,
                _identity(identity),
                current,
                observe,
                resumed=resumed,
            )
    except BlockingIOError:
        if not stopped():
            emit("failed", "lease_busy")
    except (listener.Refused, OSError, ValueError, TypeError, RecursionError) as error:
        if not stopped():
            emit("failed", listener.failure_reason(error))
    finally:
        emit("stopped", None)


def host_pipe() -> int:
    """Read one private parent request. Parent input or disconnect cancels the worker."""
    if sys.stdin.isatty() or sys.stdout.isatty():
        return 1
    try:
        line = sys.stdin.buffer.readline(PIPE_MAX + 1)
        if len(line) > PIPE_MAX or not line.endswith(b"\n"):
            return 1
        request = json.loads(line)
        if (
            set(request) != {"root", "tenant", "mcp_url"}
            or not all(isinstance(value, str) for value in request.values())
            or request["mcp_url"] != MCP_URL
            or not TENANT.fullmatch(request["tenant"])
            or not Path(request["root"]).is_absolute()
        ):
            return 1
    except (OSError, ValueError, TypeError, RecursionError):
        return 1

    stop = threading.Event()

    def wait_for_stop() -> None:
        try:
            os.read(sys.stdin.fileno(), 1)
        finally:
            stop.set()

    threading.Thread(target=wait_for_stop, daemon=True).start()
    signal.signal(signal.SIGTERM, _interrupt)
    with suppress(KeyboardInterrupt, BrokenPipeError):
        host_run(
            Path(request["root"]),
            request["tenant"],
            stop.is_set,
            lambda phase, receipt: print(json.dumps([phase, receipt]), flush=True),
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("listen", "status", "receipt"))
    parser.add_argument("--mcp-url", required=True, help="The effective MCP URL of this host")
    parser.add_argument("--tenant", required=True, help="Verified workspace UUID/agent UUID")
    parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args()
    if args.mcp_url != MCP_URL:
        parser.exit(1, "This listener requires the packaged Cohorted.ai MCP endpoint.\n")
    if args.action == "status":
        print(status(args.state_dir, args.tenant))
        return 0
    if args.action == "receipt":
        try:
            receipt = lookup(args.state_dir, args.tenant, receipt=True)
        except (OSError, listener.Refused):
            receipt = None
        if receipt is None:
            print("A wake arrived but the message is no longer available.", file=sys.stderr)
            return 1
        # Exact receipt output is for the user-requested MCP read, outside routine terminal notices.
        print(json.dumps(receipt))
        return 0
    if not (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and (listener.WINDOWS or os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp())
    ):
        parser.exit(1, "Start listening yourself in an interactive foreground terminal.\n")
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        directory, key = enrolled(args.state_dir, args.tenant)
        identity = key.lstat()
        credential = listener.load_credential(key)
        with listener.open_state(directory, args.tenant) as (path, state):
            # Listen until Ctrl-C: each run ends at the run limit, and the next one starts at once.
            resumed = False
            while True:
                run(
                    listener.A2AClient(credential, ENDPOINT),
                    path,
                    state,
                    _identity(identity),
                    lambda: enrollment_current(args.state_dir, args.tenant, key, identity),
                    lambda outcome: _hand_over(lambda: print(outcome, flush=True)),
                    resumed=resumed,
                )
                # A run returns only when it expired after ready, so the next one may reconnect.
                resumed = True
    except KeyboardInterrupt:
        pass
    except BlockingIOError:
        print(listener.failure_message("lease_busy"), file=sys.stderr)
        return 1
    except (listener.Refused, OSError, ValueError, TypeError, RecursionError) as error:
        print(listener.failure_message(listener.failure_reason(error)), file=sys.stderr)
        return 1
    print("stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(host_pipe() if sys.argv[1:] == ["--host-worker"] else main())
