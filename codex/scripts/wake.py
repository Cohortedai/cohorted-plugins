"""Wake an explicitly selected Codex chat on authorized Cohorted.ai deliveries."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import selectors
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager, suppress
from http import HTTPStatus
from pathlib import Path

import doorbell
from listener import (
    CAPACITY,
    INPUT_WAKE_VERSION,
    REQUEST_TIMEOUT,
    UUID,
    A2AClient,
    ListenerFailure,
    Refused,
    active_enrollment,
    delivery_params,
    discard_unsupported,
    fetch_available,
    listener_endpoint,
    listener_paths,
    load_credential,
    open_state,
    read_private,
    record_page,
    save_state,
)
from reconnect import BACKOFF_SECONDS, RETRY, SLEEP_JUMP_SECONDS, classify

MAX_FRAME = 256 * 1024
MAX_REQUEST = 512
MAX_LIFECYCLE_EVENTS = 32
MAX_NATIVE_NOTICE = 512
NATIVE_QUEUE_TIMEOUT = 3
NATIVE_WAKE_NOTICE = (
    "COHORTED_EVENT workspace={workspace} reference={reference}\n"
    "Fetch via a2a_fetch_delivery. Follow cohorted:inbox."
)
# Same fixed line as the Claude Code notice (plan 5.4). It rides on the capped wake only.
NATIVE_LAST_WAKE = "COHORTED_LAST_WAKE max_wakes={max_wakes}"
MAX_WAKES_LIMIT = 1000
WAKE_CAP_USAGE = "Use --max-wakes with a whole number from 1 to 1000."
# Pacing matches the Claude Code receiver (plan 5.1). A deferred wake waits; nothing is dropped.
MAX_WAKES_PER_WINDOW = 6
WINDOW_SECONDS = 600
COOLDOWN_SECONDS = 5
PACE_STEP_SECONDS = 1
MAX_GENERATION_RESETS = 3
# This many fallbacks to `RenewListener` in a row rest the signal call for an hour (C24.3).
SIGNAL_FALLBACK_LIMIT = 2
# A silent Realtime may hold the channel join, and so a stop, for no longer than this (B8-14).
JOIN_SECONDS = 8.0
# A channel whose beat gets no reply is found within these two times together.
HEARTBEAT_SECONDS = 10.0
HEARTBEAT_REPLY_SECONDS = 5.0
# In push mode, one replay when no other has run for this long, give or take the jitter (B8-25).
SAFETY_SECONDS = 60.0
SAFETY_JITTER_SECONDS = 5.0
# The follow window (B8-31): after a push read with messages, reads hold as 0.4.1's polls do, for
# one ring spacing after the last such read, and at most one starts a second.
WINDOW_HOLD_SECONDS = 10  # the 0.4.1 replay hold
WINDOW_SLACK_SECONDS = 0.01  # less than this left of a window is a rounding rest
WINDOW_STEP_SECONDS = 1
REPLAY_SECONDS = 12  # the time limit of one replay call, as in 0.4.1
LOOPBACK_SECONDS = 3  # 0.4.1 gave every loopback call this long
# With a failed renewal waiting, a replay must end before the lease does: it holds for at most the
# time left less `HOLD_MARGIN_SECONDS`. Under `END_SECONDS` no hold of 1 s fits (C26.1, C26.2).
HOLD_MARGIN_SECONDS = 3
END_SECONDS = HOLD_MARGIN_SECONDS + 1
# Two acquires in a renewal fault are at least this far apart (C27.2).
ACQUIRE_SPACING_SECONDS = 25
RELEASE_SLACK_SECONDS = 0.5  # the longest wait that keeps a release 5 s after a renewal
# The server's lease can outlive the local deadline by this, when a release did not reach it.
RELEASE_GAP_SECONDS = 2
MAX_RETRY_AFTER_SECONDS = BACKOFF_SECONDS[-1]  # a server's `Retry-After` is followed to here


def parse_max_wakes(text):
    """Return the wake cap for `--max-wakes` text, or None when no cap was asked for."""
    if text is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,3}", text) or int(text) > MAX_WAKES_LIMIT:
        raise Refused(WAKE_CAP_USAGE)
    return int(text)


def native_notice(workspace, reference, last_wake=None):
    """Return the fixed chat notice; only the capped wake carries the last-wake line."""
    text = NATIVE_WAKE_NOTICE.format(workspace=workspace, reference=reference)
    if last_wake is not None:
        text += "\n" + NATIVE_LAST_WAKE.format(max_wakes=last_wake)
    return text


class Pacer:
    """Defer wakes, never drop them: at most 6 per 600 s, and 5 s apart (plan 5.1).

    One pacer lives for a whole listen, so the window survives reconnects.
    """

    def __init__(self):
        self.times = []

    def allows(self):
        now = time.monotonic()
        self.times = [stamp for stamp in self.times if now - stamp < WINDOW_SECONDS]
        if self.times and now - self.times[-1] < COOLDOWN_SECONDS:
            return False
        return len(self.times) < MAX_WAKES_PER_WINDOW

    def record(self):
        self.times.append(time.monotonic())


def _clock():
    return time.monotonic()


class Lease:
    """Lease and push state kept across reconnect attempts (plan 5.2; B8-12 to B8-22).

    `params` carries the tenant and, while a fence is held, the fence. `link` is this listen's push
    state. It decides when to renew, open or replay, and it makes no call itself. `bind` names the
    state folder once, for `fence.json` and the diagnostic log. Without a reconnector, a run is one
    attempt.
    """

    def __init__(self, reconnector=None):
        self.params = {}
        self.reconnector = reconnector
        self.link = doorbell.PushLink(clock=_clock)
        self.channel = None
        self.fence_path = None
        self.sink = None
        self.saved = None
        self.generation_resets = 0
        self.unrenewed = False  # acquired and not renewed yet (C24.1)
        self.retries = 0  # failed renewals in a row on a live lease (B8-24)
        self.retry_at = None  # when the next of them may be tried
        self.failure = None  # the last of those errors
        self.unconfirmed = False  # polling a fence the server still holds, not renewed (C26.3)
        self.acquire_at = None  # meanwhile, when to try the acquire again
        self.held_tries = 0  # such rounds in a row
        self.confirm_gave_up = False  # until a lease call works again (B8-30)
        self.hold_until = None  # no lease call before this: the server asked to wait (R-4)
        self.replay_started = None  # when the last replay call began (C26.2)
        self.full_page = False  # the last page was full: more messages may wait (B8-28a)
        self.renewed_at = None  # when the last good renewal came back
        self.called_at = None  # when the last renewal call began (C26.3)
        self.safety_at = None  # when a push-mode safety replay is due (B8-25)
        self.window_end = None  # when the follow window ends (B8-31)
        self.window_ring = False  # a ring came in the window, and no read has started since
        # Wall and monotonic time at the last sleep check: one anchor for the whole listen (B8-22).
        self.anchor = [time.time(), time.monotonic()]
        self.rng = random.Random()  # noqa: S311 (jitter, not security)
        self.plain_only = False  # renew with `RenewListener` until one succeeds (C24.2)
        self.signal_unanswered = False  # the signal call's connection failed; not yet counted
        self.fallbacks = 0  # signal failures in a row that `RenewListener` made good (C24.3)
        # Called before each planned wait. The managed worker shows Reconnecting with it.
        self.waiting = lambda: None
        self.waits = 0

    def bind(self, directory):
        """Name the state folder once per listen. A saved fence is read here, once (B8-12)."""
        if self.fence_path is not None:
            return
        self.fence_path = directory / "fence.json"
        self.sink = doorbell.diagnostic_sink(directory / "doorbell.log")
        self.saved = doorbell.load_fence(self.fence_path)

    def sync(self):
        """Keep `params["fence"]` equal to the fence the link holds."""
        if self.link.fence is None:
            self.params.pop("fence", None)
        else:
            self.params["fence"] = self.link.fence

    def settled(self, *, unrenewed=False):
        """A lease call gave or ended a lease: no failed renewal waits for a retry (B8-24). A
        wait the server asked for (`hold_until`) is not ended by this.
        """
        self.unrenewed = unrenewed
        self.retries = 0
        self.retry_at = None
        self.failure = None
        self.unconfirmed = False

    def confirmed(self):
        if self.reconnector is not None:
            self.reconnector.lease_confirmed()

    def end_window(self):
        """No follow window is carried to a new channel, lease or attempt."""
        self.window_end = None
        self.window_ring = False

    def close_channel(self):
        """A planned close (B8-8): the socket is closed and no backoff starts."""
        self.end_window()
        channel, self.channel = self.channel, None
        if channel is not None:
            channel.close()
        self.link.channel_closed_cleanly()

    def prepare(self):
        """The attempt boundary. The fence stays as it is: only B8-16 drops it."""
        self.close_channel()


def drop_lease(lease):
    """A server refusal ended the lease (B8-16): close the channel, drop the fence, forget it."""
    lease.close_channel()
    lease.link.drop()
    lease.settled()
    lease.sync()
    if lease.fence_path is not None:
        doorbell.forget_fence(lease.fence_path)


def release_lease(client, params):
    """Release the listener lease. True when the release reached the server: any HTTP answer but
    429 or 5xx, also a refusal or a body that cannot be read. A lost connection, 429 and 5xx
    give False.
    """
    try:
        client.request("ReleaseListener", params)
    except Refused as error:
        # `classify` reads exactly a lost connection, 429 and 5xx as retryable.
        return classify(error) != RETRY
    except (ValueError, RecursionError):
        return True  # an HTTP 200 whose body is not JSON
    except (OSError, TypeError):
        return False
    return True


def finish_lease(client, lease):
    """Stop (B8-20): close the channel, release, then forget the fence only after a release that
    reached the server. The caller holds the worker's lock (C18.8).
    """
    lease.close_channel()
    if client is None or lease.link.fence is None:
        return
    if release_lease(client, dict(lease.params)):
        if lease.fence_path is not None:
            doorbell.forget_fence(lease.fence_path)
        lease.link.drop()
        lease.sync()


def wait_for_retry(lease, stopped, retry_after, started, reconnector):
    """A planned wait before the next attempt or confirm (B8-21, C18.7). The wait is shown and the
    channel is closed first. Then the host's backoff runs (when there is a reconnector), then what
    is left of `retry_after`. False when stop was asked for.
    """
    lease.waits += 1
    lease.waiting()
    lease.close_channel()
    if reconnector is not None and not reconnector.wait_before_attempt():
        return False
    if retry_after is None:
        return True
    left = retry_after - (time.monotonic() - started)
    return doorbell.stoppable_wait(max(0.0, left), stopped, clock=time.monotonic, sleep=time.sleep)


def _limits(endpoint):
    """The time limit for a doorbell lease call. Hosted calls keep the doorbell's own 21 s and
    8 s, which are 0.4.1's; on loopback 0.4.1 used 3 s for every call.
    """
    return {} if endpoint.tls else {"seconds": LOOPBACK_SECONDS}


def _asked(error):
    """The `Retry-After` of a 429 or 503, at most 300 s, or None (C26.6)."""
    seconds = getattr(error, "retry_after", None)
    if getattr(error, "status", None) not in (429, 503) or not seconds:
        return None
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _confirm_wait(lease, stopped, started):
    """The wait `confirm_signal_refusal` uses for a 429 or 503 (B8-4). A terminal run has no
    reconnect schedule, so it counts the same steps itself: 5, 30, 120, then 300 s, and never
    less than `Retry-After`.

    B8-30: it gives up instead of waiting past the lease. The longest the coming wait can last
    is its own step in a terminal run, and 300 s with the worker's schedule (which it does not
    show), never less than `Retry-After`. After that wait one renewal and 1 s must still fit.
    The wait keeps `Retry-After` in `asked`, for `_gave_up`.
    """
    tries = 0

    def wait(retry_after):
        nonlocal tries
        _shorten(lease, started)  # a renewal got no good answer (B8-27)
        began = time.monotonic()
        if retry_after is not None:
            retry_after = min(retry_after, MAX_RETRY_AFTER_SECONDS)
        wait.asked = retry_after
        longest = MAX_RETRY_AFTER_SECONDS
        if lease.reconnector is None:
            longest = BACKOFF_SECONDS[min(tries, len(BACKOFF_SECONDS) - 1)]
            tries += 1
            retry_after = max(longest, retry_after or 0)
        longest = max(longest, retry_after or 0)
        if lease.link.deadline - _clock() < doorbell.CALL_SECONDS + 1 + longest:
            return False
        return wait_for_retry(lease, stopped, retry_after, began, lease.reconnector)

    wait.asked = None
    return wait


def _lease_lost(error):
    return isinstance(error, ListenerFailure) and error.reason == "lease_lost"


def _gave_up(retry_after):
    """The error of a confirm that gave up (B8-30): one worth another try, never a lost lease.
    It is treated as a 429: no lease call for `retry_after`, or for the backoff step (R-4).
    """
    error = Refused("Cohorted.ai request failed (HTTP 429).")
    error.status = HTTPStatus.TOO_MANY_REQUESTS
    error.retry_after = retry_after
    return error


def _acquire(client, lease):
    """`CohortedAcquireListener`. The fence is saved to `fence.json` (an OSError is ignored, and
    listening goes on). The first renewal comes when 0.4.1 would send it (C24.1).
    """
    found = doorbell.acquire(
        client.endpoint, client.credential, lease.params["tenant"], **_limits(client.endpoint)
    )
    lease.link.took(found)
    lease.settled(unrenewed=True)
    lease.renewed_at = None
    lease.hold_until = None
    lease.held_tries = 0
    lease.confirm_gave_up = False
    with suppress(OSError):
        doorbell.save_fence(lease.fence_path, found.fence)
    lease.confirmed()
    lease.sync()


def _take_lease(client, lease, state, path, stopped):
    """Get a live lease (B8-16, revision 23). False when stop was asked for.

    With no fence, acquire. With a held fence past its local time, or a fence saved by an earlier
    run (adopted once), acquire first, with no takeover. A 409 means the lease may still be ours
    (a lost reply, or the second the server's lease outlives ours): the held fence is renewed
    once. When the server says that lease is lost, another listener holds it: the fence is
    dropped, and the 409 goes to the caller. No call is made while the server's `Retry-After`
    is still running (R-4). When that renewal's confirm gives up (B8-30), listening goes on: the
    held fence is polled while the server says its lease lasts; with no such time, the wait
    passes and the lease is taken again.
    """
    while True:
        taken = _take_once(client, lease, state, path, stopped)
        if taken is not None:
            return taken


def _take_once(client, lease, state, path, stopped):
    """One try of `_take_lease`. None: try again, once the wait it did has passed."""
    if lease.hold_until is not None:
        left = lease.hold_until - _clock()
        if left > 0 and not wait_for_retry(lease, stopped, left, time.monotonic(), None):
            return False
        lease.hold_until = None
    if lease.link.fence is None and lease.saved is not None:
        lease.link.took(doorbell.Lease(lease.saved, 0.0, INPUT_WAKE_VERSION))
        lease.saved = None
        lease.sync()
    held = lease.link.fence is not None
    lease.close_channel()
    try:
        _acquire(client, lease)
    except doorbell.LeaseConflict as conflict:
        if not held:
            raise
        started = _clock()
        try:
            return _renew_turn(client, lease, state, path, stopped)
        except Refused as error:
            if not _lease_lost(error):
                if _poll_held(lease, error, conflict.retry_after, started):
                    return True
                if not lease.confirm_gave_up or classify(error) != RETRY:
                    raise
                return _wait_to_take_again(lease, error, stopped)
        drop_lease(lease)
        raise conflict from None
    discard_unsupported(path, state, INPUT_WAKE_VERSION)  # where 0.4.1 does: after the acquire
    return True


def _wait_to_take_again(lease, error, stopped):
    """B8-30: the confirm after a 409 gave up, and there is no held lease to poll. Wait the
    backoff step, never less than `Retry-After`, with the fence kept. None: take the lease
    again. False: stop was asked for.
    """
    step = BACKOFF_SECONDS[min(lease.held_tries, len(BACKOFF_SECONDS) - 1)]
    lease.held_tries += 1
    wait = max(step, _asked(error) or 0)
    if not wait_for_retry(lease, stopped, wait, time.monotonic(), None):
        return False
    return None


def _poll_held(lease, error, seconds, started):
    """C26.3: the acquire got 409 and the renewal of the held fence failed with an error worth
    another try. When the server said its lease lasts `seconds` more, longer than a plain lease
    (so it is a long push lease), replays with the held fence run meanwhile: they work if that
    lease is ours, and a 401 drops it (B8-16). Only after ready.
    The local lease ends no later than the server's. No renewal is retried and nothing is
    released. The acquire is tried again 5, 30, 120, then 300 s after each failure, never
    within 25 s of the last one, and not before a wait the server asked for.
    """
    reconnector = lease.reconnector
    if classify(error) != RETRY or not seconds:
        return False
    if not lease.confirm_gave_up:
        # Only after ready, and only a long push lease. After a confirm that gave up there is no
        # other way on (B8-30).
        if reconnector is None or not reconnector.ready:
            return False
        if seconds <= doorbell.PLAIN_LEASE_SECONDS:
            return False
    now = _clock()
    end = started + seconds - 1
    if end - now < END_SECONDS:
        return False
    step = BACKOFF_SECONDS[min(lease.held_tries, len(BACKOFF_SECONDS) - 1)]
    due = max(now + step, started + ACQUIRE_SPACING_SECONDS)
    if _asked(error) is not None:
        lease.hold_until = now + _asked(error)
        due = max(due, lease.hold_until)
    lease.link.deadline = end
    lease.settled()
    lease.held_tries += 1
    lease.retries = 1
    lease.retry_at = float("inf")
    lease.failure = error
    lease.unconfirmed = True
    lease.acquire_at = due
    return True


def _count_fallback(lease):
    """A signal call failed and `RenewListener` then worked: the signal call alone is at fault."""
    lease.fallbacks += 1
    if lease.fallbacks >= SIGNAL_FALLBACK_LIMIT:
        lease.link.probe.unsupported()


def _shorten(lease, started):
    """B8-27: a plain renewal got no good answer. The server may have taken it, and so may now
    hold a 30 s lease, for which it sends no alert once it ends. So the local lease ends no later
    than that, the signal goes, and the loop polls with the held fence.
    """
    link = lease.link
    link.deadline = min(link.deadline, started + doorbell.PLAIN_LEASE_SECONDS - 1)
    link.signal = None
    lease.close_channel()


def _plain_call(client, lease, fence):
    """`CohortedRenewListener`."""
    started = lease.called_at = _clock()
    try:
        return doorbell.renew_listener(
            client.endpoint,
            client.credential,
            lease.params["tenant"],
            fence=fence,
            **_limits(client.endpoint),
        )
    except Refused as error:
        if classify(error) == RETRY:
            _shorten(lease, started)
        raise


def _renew_plain(client, lease, fence):
    """`CohortedRenewListener`, when the signal call is not to be used."""
    try:
        result = _plain_call(client, lease, fence)
    except Refused:
        lease.signal_unanswered = False  # the signal call alone is not shown to be at fault
        raise
    lease.plain_only = False
    if lease.signal_unanswered:
        lease.signal_unanswered = False
        _count_fallback(lease)
    return result


def _fall_back(client, lease, fence, error):
    """The signal call failed with an answer that proves nothing: `RenewListener` decides in the
    same turn, as the 0.4.1 renewal would (C24.2). Only its answer can stop listening.
    """
    unsupported = isinstance(error, doorbell.SignalUnsupported)
    if unsupported:
        lease.link.probe.unsupported()  # an older server: rest the signal call at once (B8-3)
    try:
        result = _plain_call(client, lease, fence)
    except Refused:
        lease.plain_only = True  # one call per try from now on
        raise
    if not unsupported:
        _count_fallback(lease)
    return result


def _renew_with_signal(client, lease, state, stopped):
    """One renewal through `CohortedRenewSignal` and what follows when it fails (C24.2). It
    returns the lease or renewal gained, or None when stop cut a confirm short.
    """
    link = lease.link
    endpoint, credential = client.endpoint, client.credential
    tenant, fence = lease.params["tenant"], link.fence
    try:
        result = doorbell.renew_signal(
            endpoint,
            credential,
            tenant,
            fence=fence,
            cursor=state["cursor"],
            report=lease.sink,
            **_limits(endpoint),
        )
    except doorbell.SignalCallRefused:
        started = _clock()
        wait = _confirm_wait(lease, stopped, started)
        try:
            result = doorbell.confirm_signal_refusal(
                endpoint,
                credential,
                tenant,
                fence=fence,
                wait=wait,
                **_limits(endpoint),
            )
        except Refused as error:
            if classify(error) == RETRY:
                lease.plain_only = True
                _shorten(lease, started)
            raise
        if result is not None:
            link.probe.unsupported()
        elif not stopped():
            lease.plain_only = lease.confirm_gave_up = True
            _shorten(lease, started)
            raise _gave_up(wait.asked) from None
        return result
    except Refused as error:
        if getattr(error, "status", None) == HTTPStatus.TOO_MANY_REQUESTS or _asked(error):
            raise  # B8-21 and R-4: the server asked us to wait, so no second call now
        if isinstance(error, ListenerFailure) and error.reason == "connection_failed":
            # No second call in this turn: a hung server would hold the loop twice.
            lease.plain_only = lease.signal_unanswered = True
            raise
        return _fall_back(client, lease, fence, error)
    lease.fallbacks = 0
    return result


def _renew(client, lease, state, stopped):
    """One renewal with the held fence (B8-3, B8-4, C24.2). False when stop cut a confirm
    short.
    """
    link = lease.link
    lease.called_at = _clock()
    if lease.plain_only or not link.probe.may_try():
        result = _renew_plain(client, lease, link.fence)
    else:
        result = _renew_with_signal(client, lease, state, stopped)
        if result is None:
            return False
    if isinstance(result, doorbell.Renewal) and result.signal is None and not result.signal_invalid:
        # Flag off (H19): the plain lease keeps the 0.4.1 renewal timing.
        link.renewed(doorbell.Lease(*result[:3]))
        if result.behind:
            link.request_replay("behind")
    else:
        link.renewed(result)
    lease.settled()
    lease.renewed_at = _clock()
    lease.hold_until = None
    lease.held_tries = 0
    lease.confirm_gave_up = False
    lease.sync()
    lease.confirmed()
    return True


def _after_renewal(lease):
    """Channel handling after a renewal (B8-8): no signal closes the channel; a new signal is
    refreshed on the open channel, or the channel is reopened when the topic changed.
    """
    if lease.channel is None or getattr(lease.channel, "is_socket", False):
        return  # the server's own socket needs no token
    if lease.link.signal is None:
        lease.close_channel()
        return
    try:
        action = lease.channel.refresh(lease.link.signal)
    except ListenerFailure:
        lease.channel = None
        lease.link.socket_failed()
        return
    if action == doorbell.REOPEN:
        lease.close_channel()


class Attempt:
    """What one run of the wake loop has done with its lease."""

    def __init__(self):
        # A replay page was read since the run began or since its last new lease. No channel is
        # opened before it, so a slow open delays no waiting message (C23.2).
        self.read = False
        # That page's messages are done too. Until then a due renewal waits, as long as the
        # lease still covers a whole replay call.
        self.delivered = False
        # A lease was taken inside the run: its first good page starts the backoff again.
        self.new_lease = False


def _margin(state):
    """Renewal margin: 5 s with waiting events, 15 s without (0.4.1)."""
    return 5 if state["pending"] else 15


def _waiting(lease, state):
    """Whether a message waits: one in the state, or more behind a full replay page."""
    return bool(state["pending"]) or lease.full_page


def _renew_turn(client, lease, state, path, stopped, *, retry=False):
    """Renew now, then apply the 0.4.1 time-left rule (B8-16). False when stop was asked for.

    With `retry`, a failure that `_retry_later` keeps does not end the run (B8-24): delivery goes
    on with the lease still held.
    """
    try:
        renewed = _renew(client, lease, state, stopped)
    except Refused as error:
        if not retry or not _retry_later(client, lease, error):
            raise
        return True
    if not renewed:
        return False
    discard_unsupported(path, state, INPUT_WAKE_VERSION)
    _after_renewal(lease)
    if time.monotonic() + _margin(state) >= lease.link.deadline:
        lease.link.expire()
        raise Refused("Listener lease has insufficient time remaining.")
    return True


def _retry_later(client, lease, error):
    """B8-24: a renewal failed with an error worth another try. False: it is not one.

    The next try comes 5, 30, 120, then 300 s after each failure, and the last one early enough
    to end before the lease does, when that is still 5 s away (C26.3). A plain 30 s lease gets no
    second try (`_end_lease` follows it). After a 429, or a 503 with `Retry-After`, no lease call
    is made for the time asked, or for the step when a 429 names none (R-4).
    """
    if classify(error) != RETRY:
        return False
    now = _clock()
    link = lease.link
    step = BACKOFF_SECONDS[min(lease.retries, len(BACKOFF_SECONDS) - 1)]
    lease.retries += 1
    lease.unrenewed = False
    lease.failure = error
    asked = _asked(error)
    due = now + step
    if asked is not None or getattr(error, "status", None) == HTTPStatus.TOO_MANY_REQUESTS:
        lease.hold_until = now + (asked or step)
        due = max(lease.hold_until, now + BACKOFF_SECONDS[0])  # the 5 s spacing too
    else:
        limit = _limits(client.endpoint).get("seconds", doorbell.CALL_SECONDS)
        last = link.deadline - limit - 1
        if now + BACKOFF_SECONDS[0] <= last < due:
            due = last
    plain = link.signal is None and link.deadline - now <= doorbell.PLAIN_LEASE_SECONDS - 1
    lease.retry_at = float("inf") if plain else due
    return True


def _held_margin(state):
    """B8-28a: how long before the lease ends a held renewal still runs. Room for the next call
    the loop may make (a fetch while a message waits, else a replay) and then for the renewal
    itself, at its 8 s limit. Never later than 0.4.1's rule.
    """
    next_call = REQUEST_TIMEOUT if state["pending"] else REPLAY_SECONDS
    return max(_margin(state), next_call + doorbell.CALL_SECONDS)


def _renewal_due(lease, state):
    """Whether to renew the live lease now.

    A failed renewal waits for its retry time (B8-24). While a message waits, no early,
    scheduled push or retried renewal goes ahead of it (C28). Such a held renewal runs once the
    lease has room only for the next call and the renewal (B8-28a), and so does any renewal while
    more messages may wait behind a full page, whose next read takes the longest. A 30 s lease with
    only fetches to come keeps 0.4.1's own 5 s rule. None runs within 5 s of the last good one.
    Right after an acquire only the 0.4.1 time-left rule renews (C24.1).
    """
    link = lease.link
    if lease.retry_at is not None and _clock() < lease.retry_at:
        return False
    if _waiting(lease, state):
        floor = lease.renewed_at
        if floor is not None and _clock() < floor + doorbell.RENEW_FLOOR_SECONDS:
            return False
        held = (
            lease.full_page
            or lease.retry_at is not None
            or link.signal is not None
            or link.deadline - _clock() >= doorbell.PLAIN_LEASE_SECONDS
        )
        return _clock() >= link.deadline - (_held_margin(state) if held else _margin(state))
    if lease.retry_at is not None:
        return True
    if lease.unrenewed:
        return _clock() >= link.deadline - _margin(state)
    return link.renewal_due(_margin(state))


def _end_lease(client, lease, stopped):
    """C26.1: a renewal failed, and the lease no longer covers a replay call.

    When the server answered it (a 5xx with no `Retry-After`), it can be reached: release the
    lease, so the next turn takes a new one at once. A release that did not reach it is followed
    by a wait past the old lease's end. After a lost connection, a timeout or an asked wait, the
    error ends the run, as in 0.4.1, and the next one acquires. At the end of a lease polled
    after a 409 (C26.3), wait past that end too: the server's lease is over by then. False when
    stop was asked for. Nothing here takes a lease over.
    """
    error = lease.failure
    answered = getattr(error, "status", None) not in (None, HTTPStatus.TOO_MANY_REQUESTS)
    lease.close_channel()
    if not lease.unconfirmed:
        if not answered or _asked(error) is not None:
            if lease.hold_until is not None:
                # The wait counts from the error, not from now.
                error.retry_after = max(0.0, lease.hold_until - _clock())
            lease.settled()
            raise error
        # A release is a lease call too. When 5 s after the last renewal call is at most half a
        # second away (network delay and whole-second holds), wait for it. A renewal that
        # failed later than that leaves no room: the release goes at once (C26.1), as waiting
        # would hold up delivery.
        gap = lease.called_at + doorbell.RENEW_FLOOR_SECONDS - _clock()
        if 0 < gap <= RELEASE_SLACK_SECONDS and not doorbell.stoppable_wait(
            gap, stopped, clock=time.monotonic, sleep=time.sleep
        ):
            return False
        if release_lease(client, dict(lease.params)):
            drop_lease(lease)
            return True
    left = max(0.0, lease.link.deadline + RELEASE_GAP_SECONDS - time.monotonic())
    if not wait_for_retry(lease, stopped, left, time.monotonic(), None):
        return False
    lease.link.expire()
    lease.settled()
    return True


def _safety_due(lease, state):
    """B8-25: in push mode, whether one replay is due because no other has run for about a
    minute. A due renewal goes first.
    """
    return (
        lease.safety_at is not None
        and _clock() >= lease.safety_at
        and not _renewal_due(lease, state)
    )


def _open_channel_if_due(client, lease):
    """Open the doorbell channel when the link says it is due. A failure only starts a backoff."""
    if lease.channel is not None or not lease.link.socket_due():
        return
    try:
        lease.channel = doorbell.open_alerts(
            lease.link,
            client.endpoint,
            client.credential,
            lease.params["tenant"],
            report=lease.sink,
            join_seconds=JOIN_SECONDS,
            heartbeat_seconds=HEARTBEAT_SECONDS,
            heartbeat_reply_seconds=HEARTBEAT_REPLY_SECONDS,
        )
    except ListenerFailure:
        lease.link.socket_failed()
        return
    lease.end_window()
    lease.link.opened()


def _window_hold(lease):
    """B8-31 and C33.2: the whole seconds the next follow-window read may hold, or 0 when no such
    read may run. The hold is cut to the window's end and to the lease time left (C26.2).
    """
    if lease.window_end is None:
        return 0
    now = _clock()
    left = lease.window_end - now
    if left <= WINDOW_SLACK_SECONDS:
        lease.window_end = None
        return 0
    covered = int(lease.link.deadline - now - HOLD_MARGIN_SECONDS)
    return max(0, min(math.ceil(left), WINDOW_HOLD_SECONDS, covered))


def _step(lease, timeout):
    """One channel step. A failed channel is closed and backs off (B8-7); None means it failed."""
    try:
        return lease.channel.step(timeout)
    except ListenerFailure:
        lease.channel = None
        lease.link.socket_failed()
        return None


def _check_wall_jump(lease, anchor):
    """Mac sleep (B8-22): a wall-clock step the monotonic clock did not see closes the channel and
    makes the next renewal due at once.
    """
    wall, mono = time.time(), time.monotonic()
    if (wall - anchor[0]) - (mono - anchor[1]) > SLEEP_JUMP_SECONDS:
        lease.close_channel()
        if lease.link.fence is not None:
            lease.link.expire()
            lease.settled()
    anchor[0], anchor[1] = wall, mono


def _replayed(lease, kind, events):
    """A good page of any kind: tell the link, and start the safety timer again (B8-25).

    B8-31: a push read with messages (`kind` is set) opens the follow window, or starts it again.
    After any page with messages a ring kept by the ring spacing is forgotten: its message was
    stored before this page was asked for, so it makes no extra empty replay.
    """
    lease.full_page = events == CAPACITY
    if events:
        lease.link.rings.forget()
        if kind is not None:
            lease.window_end = _clock() + doorbell.RING_SPACING_SECONDS
    if kind is not None:
        lease.link.replayed(kind, events=events, limit=CAPACITY)
    jitter = lease.rng.uniform(-SAFETY_JITTER_SECONDS, SAFETY_JITTER_SECONDS)
    lease.safety_at = _clock() + SAFETY_SECONDS + jitter


def _replay(client, lease, state, path, kind, wait):
    """One replay page (B8-10, B8-19). Returns True when a normal page was recorded.

    A generation reset with a cursor is saved and no page is recorded, at most three times in a
    row (C19.7); with alerts on one more read is then asked for at once. Any other reset is
    refused by `record_page`, as in 0.4.1. With a failed renewal waiting, the hold and the call's
    time limit end before the lease does (C26.2), and so does a follow-window read's limit.

    Every read asks for message version 2 and its page is checked with 2 (C34.1): the server gives
    each read what its input-wake setting allows at that moment. A version taken from the last
    lease answer would make it skip an "input needed" message for good.
    """
    link = lease.link
    limit = REPLAY_SECONDS
    if lease.retries:
        left = link.deadline - time.monotonic()
        wait = max(0, min(wait, int(left - HOLD_MARGIN_SECONDS)))
        limit = wait + 2 if wait else min(REPLAY_SECONDS, left - 1)
    elif kind == "follow":
        limit = min(REPLAY_SECONDS, link.deadline - time.monotonic() - 1)
    lease.replay_started = time.monotonic()
    lease.window_ring = False  # this read sees what any ring so far was for
    replay = delivery_params(lease.params, INPUT_WAKE_VERSION, limit=CAPACITY, waitSeconds=wait)
    if state["cursor"] is not None:
        replay["cursor"] = state["cursor"]
    page = client.request("ReplayDeliveries", replay, timeout=limit)
    if time.monotonic() >= link.deadline:
        link.expire()
        raise Refused("Listener lease expired.")
    cursor = doorbell.generation_reset(page)
    if cursor is not None and lease.generation_resets < MAX_GENERATION_RESETS:
        lease.generation_resets += 1
        updated = {**state, "cursor": cursor, "pending": []}
        save_state(path, updated)
        state.update(updated)
        _replayed(lease, kind, 0)
        if kind is not None:
            link.request_replay("more")  # a message may wait after the new cursor (B8-10)
        return False
    record_page(path, state, page, CAPACITY, INPUT_WAKE_VERSION)
    # record_page refused any reset, so this page is a normal one.
    lease.generation_resets = 0
    _replayed(lease, kind, len(page["events"]))
    return True


def post_notice(executable, thread, message):
    """Queue one fixed notice in the chat. Errors are ignored; it is the last word on a failure."""
    env = {key: os.environ[key] for key in ("HOME", "CODEX_HOME") if key in os.environ}
    env["PATH"] = os.defpath
    with suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(  # noqa: S603
            [str(executable), "queue", "--thread", thread, "--message", message],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=NATIVE_QUEUE_TIMEOUT,
            check=False,
        )


class AppServer:
    ready_message = "Ready: private Codex thread and Cohorted.ai replay confirmed"

    def __init__(self, child, stopped, max_wakes=None):
        self.child = child
        self.stopped = stopped
        self.buffer = bytearray()
        self.request_id = 0
        self.max_wakes = max_wakes
        self.count = 0

    def send(self, method, params=None, request_id=None):
        message = {"method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        frame = json.dumps(message).encode() + b"\n"
        fd = self.child.stdin.fileno()
        os.set_blocking(fd, False)
        if len(frame) > MAX_REQUEST or os.write(fd, frame) != len(frame):
            raise Refused("App-server request could not be written.")

    def receive(self, deadline):
        fd = self.child.stdout.fileno()
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while not self.stopped() and time.monotonic() < deadline:
                newline = self.buffer.find(b"\n")
                if (newline if newline >= 0 else len(self.buffer)) > MAX_FRAME:
                    raise Refused("App-server frame exceeded its limit.")
                if newline >= 0:
                    frame = bytes(self.buffer[:newline])
                    del self.buffer[: newline + 1]
                    message = json.loads(frame)
                    if not isinstance(message, dict):
                        raise Refused("Invalid app-server message.")
                    return message
                if selector.select(min(0.2, max(0, deadline - time.monotonic()))):
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        raise Refused("App-server exited.")
                    self.buffer.extend(chunk)
        raise Refused("App-server request stopped or timed out.")

    def request(self, method, params, deadline, events):
        self.request_id += 1
        self.send(method, params, self.request_id)
        while True:
            message = self.receive(deadline)
            if "id" not in message:
                events(message)
                continue
            result = message.get("result")
            if (
                message["id"] != self.request_id
                or "error" in message
                or not isinstance(result, dict)
            ):
                raise Refused("App-server request failed.")
            return result

    def start(self, root):
        deadline = time.monotonic() + 10
        self.request(
            "initialize",
            {"clientInfo": {"name": "cohorted", "version": "0.2.0"}},
            deadline,
            lambda _: None,
        )
        self.send("initialized")
        result = self.request(
            "thread/start",
            {
                "cwd": str(root),
                "ephemeral": True,
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "developerInstructions": "Acknowledge the Cohorted.ai event. Do not call tools.",
            },
            deadline,
            lambda _: None,
        )
        sandbox = result.get("sandbox")
        thread = result.get("thread")
        if (
            result.get("approvalPolicy") != "never"
            or result.get("cwd") != str(root)
            or not isinstance(sandbox, dict)
            or sandbox.get("type") != "readOnly"
            or sandbox.get("networkAccess", False) is not False
            or not isinstance(thread, dict)
            or thread.get("ephemeral") is not True
            or not isinstance(thread.get("id"), str)
            or not thread["id"]
        ):
            raise Refused("App-server did not confirm the requested policy.")
        self.thread_id = thread["id"]

    def capped(self):
        return self.max_wakes is not None and self.count >= self.max_wakes

    def wake(self, reference, report):
        deadline = time.monotonic() + 60
        lifecycle = set()
        last = self.max_wakes is not None and self.count + 1 == self.max_wakes
        output = f"COHORTED_EVENT reference={reference}"
        if last:
            output += "\n" + NATIVE_LAST_WAKE.format(max_wakes=self.max_wakes)

        def event(message):
            params = message.get("params")
            method = message.get("method")
            if method not in ("turn/started", "turn/completed") or not isinstance(params, dict):
                return
            turn = params.get("turn")
            if params.get("threadId") != self.thread_id or not isinstance(turn, dict):
                return
            turn_id = turn.get("id")
            if isinstance(turn_id, str) and len(lifecycle) < MAX_LIFECYCLE_EVENTS:
                lifecycle.add((method, turn_id, turn.get("status") == "completed"))

        result = self.request(
            "turn/start",
            {
                "threadId": self.thread_id,
                "input": [],
                "turnTrigger": "cohorted_delivery",
                "toolOutput": {
                    "name": "cohorted_delivery",
                    "namespace": None,
                    "output": output,
                    "retain": False,
                },
            },
            deadline,
            event,
        )
        turn = result.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            raise Refused("App-server did not return a turn ID.")
        report("Turn request accepted")
        while not any(
            method == "turn/completed" and tid == turn_id for method, tid, _ in lifecycle
        ):
            event(self.receive(deadline))
        if not any(method == "turn/started" and tid == turn_id for method, tid, _ in lifecycle):
            raise Refused("Matching model turn did not start.")
        if ("turn/completed", turn_id, True) not in lifecycle:
            raise Refused("Matching model turn did not complete.")
        report("Turn started and completed")
        self.count += 1


class NativeQueue:
    ready_message = "Ready: selected Codex chat and Cohorted.ai replay confirmed"

    def __init__(self, executable, thread, tenant, stopped, max_wakes=None):
        self.workspace = tenant.partition("/")[0]
        placeholder_cap = None if max_wakes is None else MAX_WAKES_LIMIT
        placeholder = native_notice(self.workspace, "R" * 100, placeholder_cap)
        if len(placeholder.encode()) > MAX_NATIVE_NOTICE:
            raise Refused("Native wake notice exceeds its size limit.")
        self.executable = executable
        self.thread = thread
        self.stopped = stopped
        self.max_wakes = max_wakes
        self.count = 0
        self.queue_failed = False

    def capped(self):
        return self.max_wakes is not None and self.count >= self.max_wakes

    def wake(self, reference, report):
        if self.stopped():
            return
        last = self.max_wakes is not None and self.count + 1 == self.max_wakes
        message = native_notice(self.workspace, reference, self.max_wakes if last else None)
        env = {key: os.environ[key] for key in ("HOME", "CODEX_HOME") if key in os.environ}
        env["PATH"] = os.defpath
        try:
            result = subprocess.run(  # noqa: S603
                [
                    str(self.executable),
                    "queue",
                    "--thread",
                    self.thread,
                    "--message",
                    message,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=NATIVE_QUEUE_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            self.queue_failed = True
            raise Refused("Queue outcome unconfirmed. Submission will not be retried.") from None
        if result.returncode:
            self.queue_failed = True
            raise Refused("Queue outcome unconfirmed. Submission will not be retried.")
        self.count += 1
        report("Queue command accepted")


@contextmanager
def open_wake_state(directory, tenant, thread):
    with open_state(directory, tenant) as (path, state):
        binding_path = directory / "wake-target.json"
        binding = {"mode": "native" if thread else "private", "thread": thread, "tenant": tenant}
        try:
            saved = json.loads(read_private(binding_path, 512))
        except FileNotFoundError:
            if thread and path.exists():
                raise Refused("Use a fresh state directory for this native chat.") from None
            save_state(binding_path, binding)
        else:
            if saved != binding:
                raise Refused("State directory belongs to another wake mode or chat.")
        yield path, state


def _has_exact_input_task(task, kind):
    if not isinstance(task, dict):
        return False
    status = task.get("status")
    expected = "TASK_STATE_INPUT_REQUIRED" if kind == "input_required" else "TASK_STATE_SUBMITTED"
    if not isinstance(status, dict) or status.get("state") != expected:
        return False
    history = task.get("history")
    if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], dict):
        return False
    parts = history[0].get("parts")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
        return False
    message = parts[0].get("text")
    return isinstance(message, str) and bool(message)


def run_wake(  # noqa: PLR0911, PLR0912, PLR0915 (one bounded attempt of the wake loop)
    client, path, state, host, stopped, report, *, pacer=None, link=None
):
    """Run one attempt of wakes. Without `link` the attempt owns the lease and ends it on exit.

    With `link` (the reconnect loop), the lease and its push state stay with the caller, which ends
    the listen with `finish_lease`. A retry renews the held live fence only when a renewal is due
    (C18.7), after its first replay when the lease still covers one; with no live fence it
    acquires first (B8-16).
    """
    pacer = Pacer() if pacer is None else pacer
    lease = Lease() if link is None else link
    lease.bind(path.parent)
    lease.params.setdefault("tenant", state["tenant"])
    push = lease.link
    attempt = Attempt()
    lease.full_page = False
    lease.end_window()
    try:
        # A Mac sleep since the last check is seen before the lease is called live (B8-22).
        _check_wall_jump(lease, lease.anchor)
        if lease.failure is not None and push.deadline - time.monotonic() < END_SECONDS:
            push.expire()  # what is left of that lease is too short for a replay
        # A lease still live here is the one an earlier, failed attempt held. When the server says
        # on this attempt's first read that it is lost, it is taken again at once (B8-32). A lease
        # polled after a 409 may be another listener's: it is left to B8-16.
        retake = push.lease_live() and not lease.unconfirmed
        if not push.lease_live():
            lease.settled()
            if not _take_lease(client, lease, state, path, stopped):
                return  # stop was asked for
        ready = False
        renew_soon = False
        while not stopped():
            _check_wall_jump(lease, lease.anchor)
            waits = lease.waits
            attempt.delivered = attempt.delivered or (attempt.read and not _waiting(lease, state))
            if lease.unconfirmed and _clock() >= lease.acquire_at:
                lease.settled()
                push.expire()  # try the acquire again (C26.3)
            if lease.failure is not None and push.deadline - time.monotonic() < END_SECONDS:
                if not _end_lease(client, lease, stopped):
                    return
                continue
            if not push.lease_live():
                retake = False
                if not _take_lease(client, lease, state, path, stopped):
                    return
                attempt, renew_soon = Attempt(), False
                attempt.new_lease = True
                lease.full_page = False
            elif _renewal_due(lease, state) and (
                attempt.delivered
                or _waiting(lease, state)
                or push.deadline - time.monotonic() <= REPLAY_SECONDS + 1
            ):
                if not _renew_turn(client, lease, state, path, stopped, retry=True):
                    return
                renew_soon = False
            if lease.waits != waits and lease.reconnector is not None:
                ready = False  # Reconnecting was shown: the next good replay ends it
            if stopped():
                return
            if lease.channel is not None and push.rings.ignoring:
                lease.close_channel()
            pending = state["pending"]
            if attempt.read and not pending:
                _open_channel_if_due(client, lease)
            if lease.channel is not None:
                hold = _window_hold(lease)
                # In the follow window the held read is the wait, not the channel step.
                events = _step(lease, 0.0 if pending or hold else 1.0)
                if events is not None:
                    push.steady()
                    if hold and "ring" in events:
                        # The next window read sees its message: no ring replay is asked for.
                        lease.window_ring = True
                        events = [kind for kind in events if kind != "ring"]
                    action = push.events(events)
                    if action:
                        lease.close_channel()
                        renew_soon = action == "renew"
            hold = _window_hold(lease) if lease.channel is not None else 0
            if lease.window_ring and not hold:
                lease.window_ring = False
                push.events(["ring"])  # no window read is left for it: it goes the ring's way
            pushing = lease.channel is not None
            kind = push.replay_due() if pushing else None
            if pending:
                if not pacer.allows():
                    # Deferred, not dropped: the event stays pending and is fetched after the wait.
                    time.sleep(PACE_STEP_SECONDS)
                    continue
                event = pending[0]
                left = push.deadline - time.monotonic()
                if left < 1:
                    # Too little lease for a fetch: the message stays pending (B8-29).
                    push.expire()
                    raise Refused("Listener lease expired.")
                try:
                    result = client.request(
                        "FetchDelivery",
                        delivery_params(
                            lease.params, INPUT_WAKE_VERSION, sequence=event["sequence"]
                        ),
                        timeout=min(REQUEST_TIMEOUT, left),
                    )
                except Refused as error:
                    if not (retake and _lease_lost(error)):
                        raise
                    retake = False
                    drop_lease(lease)  # B8-32: the next turn acquires, in this attempt
                    continue
                retake = False
                available = fetch_available(result, event, require_reference=True)
                if (
                    available
                    and event["version"] == INPUT_WAKE_VERSION
                    and not _has_exact_input_task(result.get("task"), event["kind"])
                ):
                    raise Refused("Invalid fetch result.")
                if stopped():
                    return
                if time.monotonic() >= push.deadline:
                    push.expire()
                    raise Refused("Listener lease expired.")
                updated = {**state, "pending": pending[1:]}
                # Commit submission intent before RPC. A crash in this gap may drop a wake.
                save_state(path, updated)
                state.update(updated)
                if available and not stopped() and time.monotonic() < push.deadline:
                    host.wake(result["reference"], report)
                    pacer.record()
                    capped = getattr(host, "capped", None)
                    if capped is not None and capped():
                        # The capped wake was the last one; later messages stay pending, unfetched.
                        return
                continue
            if pushing and kind is None:
                if hold and not _renewal_due(lease, state):
                    kind = "follow"  # a held read of the follow window; a due renewal goes first
                elif _safety_due(lease, state):
                    kind = "safety"
                else:
                    continue
            if renew_soon and lease.retry_at is None and not lease.full_page:
                # B8-18: renew as soon as the floor allows, with no held replay before it.
                time.sleep(PACE_STEP_SECONDS)
                continue
            if kind == "follow":
                since = time.monotonic() - lease.replay_started
                if since < WINDOW_STEP_SECONDS:
                    time.sleep(WINDOW_STEP_SECONDS - since)  # at most one read a second
                    continue
                wait = hold
            else:
                # Push mode replays with waitSeconds=0 (B8-19), and so does the first page of a
                # run or of a new lease (C23.2), and the page after a full one (B8-28a). The
                # polling body keeps the 0.4.1 hold.
                wait = 0 if pushing or not attempt.read or lease.full_page else 10
            if lease.retries:
                if push.deadline - time.monotonic() < END_SECONDS:
                    continue  # no replay fits: `_end_lease` is next
                started_at = lease.replay_started
                since = PACE_STEP_SECONDS if started_at is None else time.monotonic() - started_at
                if since < PACE_STEP_SECONDS:
                    time.sleep(PACE_STEP_SECONDS - since)  # at most one replay a second
                    continue
            try:
                recorded = _replay(client, lease, state, path, kind, wait)
            except Refused as error:
                if not (retake and _lease_lost(error)):
                    raise
                retake = False
                drop_lease(lease)  # B8-32: the next turn acquires, in this attempt
                continue
            retake = False
            if recorded:
                attempt.read = True
                # An acquire and a good page: the backoff starts again, as in 0.4.1. A fence
                # that is only polled is no new acquire (C26.3).
                healthy = (not ready or attempt.new_lease) and not lease.unconfirmed
                if healthy and lease.reconnector is not None:
                    lease.reconnector.mark_healthy()
                    attempt.new_lease = False
                if not ready:
                    report(host.ready_message)
                    ready = True
    finally:
        if link is None:
            finish_lease(client, lease)


def main():  # noqa: PLR0915
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable", action="store_true", required=True)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--credential-file", type=Path)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--thread", help="Wake this existing native Codex chat UUID.")
    parser.add_argument("--max-wakes", help="Stop after this many wakes (1 to 1000).")
    args = parser.parse_args()
    try:
        max_wakes = parse_max_wakes(args.max_wakes)
    except Refused as exc:
        parser.exit(1, f"{exc}\n")
    key = os.environ.get("OPENAI_API_KEY")
    if not args.codex.is_absolute() or not os.access(args.codex, os.X_OK):
        parser.error("Supply an absolute, executable --codex path.")
    if not re.fullmatch(f"{UUID}/{UUID}", args.tenant):
        parser.error("Use workspace/agent UUIDs.")
    if args.thread is not None and not re.fullmatch(UUID, args.thread):
        parser.error("--thread requires the exact chat UUID.")
    if args.thread is None and not key:
        parser.error("Set OPENAI_API_KEY for private app-server mode.")
    stop = False
    endpoint = None

    def signal_stop(_signum, _frame):
        nonlocal stop
        stop = True

    def stopped():
        return stop or (
            endpoint is not None and not active_enrollment(args.state_dir, endpoint, args.tenant)
        )

    def report(message):
        print(message, flush=True)

    signal.signal(signal.SIGINT, signal_stop)
    signal.signal(signal.SIGTERM, signal_stop)
    try:
        endpoint = listener_endpoint()
        directory, credential_file = listener_paths(
            args.state_dir,
            args.credential_file,
            endpoint,
            args.tenant,
            f"wake-{args.thread or 'private'}",
        )
        client = A2AClient(load_credential(credential_file), endpoint)
        if args.thread is not None:
            with open_wake_state(directory, args.tenant, args.thread) as (path, state):
                run_wake(
                    client,
                    path,
                    state,
                    NativeQueue(args.codex, args.thread, args.tenant, stopped, max_wakes),
                    stopped,
                    report,
                )
            return
        with (
            open_wake_state(directory, args.tenant, None) as (path, state),
            tempfile.TemporaryDirectory(prefix="cohorted-codex-") as directory,
        ):
            root = Path(directory).resolve()
            home = root / "codex-home"
            home.mkdir(mode=0o700)
            with subprocess.Popen(  # noqa: S603
                [str(args.codex), "app-server", "--listen", "stdio://"],
                cwd=root,
                env={
                    "HOME": str(root),
                    "CODEX_HOME": str(home),
                    "OPENAI_API_KEY": key,
                    "PATH": os.defpath,
                },
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as child:
                try:
                    host = AppServer(child, stopped, max_wakes)
                    host.start(root)
                    run_wake(
                        client,
                        path,
                        state,
                        host,
                        stopped,
                        report,
                    )
                finally:
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()
    except Refused as exc:
        if not stopped():
            parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, TypeError, RecursionError):
        parser.exit(1, "Wake runner stopped on a protocol, state, or I/O error.\n")


if __name__ == "__main__":
    main()
