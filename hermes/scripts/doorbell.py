"""Push doorbell client for the Cohorted.ai listeners (plan 6.1-6.2).

The file is byte-identical in the four host packages (Claude Code, Codex, Antigravity, Hermes).
It uses only the standard library and the package's own `listener.py`, and it keeps Python 3.9
syntax, because the Claude Code hooks run under the system Python.

`acquire` takes the listener lease and `renew_listener` renews it (`CohortedRenewListener`, the
plain 30 s lease). The push channel is the server's own alert socket, `/a2a/ws`. `open_alerts`
opens it: `open_socket` upgrades with the listener key in the `Authorization` header only, sends a
`hello` with the tenant and the lease fence, and waits for `ready`. `Socket.step` does not wait
for the network beyond its timeout. A `ring` event means only that a delivery may be waiting. The
host then replays through its normal path, and the server authorizes every read again. After every
`ready` the host replays once (`opened` asks for it), because a new socket gets no first ring.

The server ends each socket itself after about 55 s with `bye` `time_up`; `step` then gives a
`bye` event and the link opens another at once, after 0.2 to 2 s. The upgrade is refused (HTTP 404
or 403) by a server that has no socket or has it off: `open_alerts` then raises
`ListenerFailure("connection_failed")`, and the link waits 5, 15 and then 30 minutes before it
tries again. The host polls meanwhile. While the socket is wanted, renewals are plain 30 s ones
(the socket renews the lease on the server too). `COHORTED_ALERT_SOCKET=0` in the environment
turns the socket off.

Trouble with the socket never stops a listener: `open_alerts` and the socket it returns raise only
`ListenerFailure("connection_failed")` for it. For a TLS failure, one fixed line goes to the
`report` function the host passes in, if it passes one.

A host may shorten a call's time limit (`seconds=`) and a socket's two ping times (`ping_seconds=`,
`pong_seconds=` on `open_socket`). Each applies to that call or that socket only. None means this
module's constant. Any other value must be above 0 and at most that constant, or it is a
`ValueError`: a fault in the host.

Nothing here prints or logs, because a host's stdout and stderr carry its own messages. A
credential and a fence never appear in an exception message or a traceback. The files this module
writes are a fence file (0600), which `save_fence` writes and which holds the fence and, when the
host gives one, an owner text; and the diagnostic file, which `diagnostic_sink` writes only when
the host passes it as `report`. The diagnostic file holds only the one fixed line and a UTC time.

`PushLink` is the push state of one listen run: the lease and the timing of the alert socket. It
makes no call and opens no socket, and it reads only its injected clock. The host does all the
I/O and reports each result to it. `generation_reset`, `forget_fence` and `stoppable_wait` are
the small helpers a host uses with it.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import random
import re
import selectors
import socket
import ssl
import stat
import struct
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple, TypeVar

# Imported as a package module (Hermes loads this file that way) or run as a script (the other
# hosts). Either way `listener` names the same module the host's own `live` or script uses.
if __package__:
    from . import listener
    from .listener import Endpoint, ListenerFailure, Refused, read_private, save_state
else:
    import listener
    from listener import Endpoint, ListenerFailure, Refused, read_private, save_state

HTTPS_PORT = 443
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_BYTES = 64 * 1024
MAX_SOCKET_FRAME_BYTES = 16 * 1024  # the server's own cap on a socket frame
MAX_MESSAGE_BYTES = 256 * 1024
MAX_CONTROL_BYTES = 125
MAX_HANDSHAKE_BYTES = 8192
MAX_RESPONSE_BYTES = 256 * 1024
MAX_TIMESTAMP_CHARS = 64
# The longest `Retry-After` this client accepts on a 409, 429 or 503 (`_refused_status`).
MAX_WAIT_SECONDS = 3780
# The server's longest lease, for an acquire and for a renewal.
PLAIN_LEASE_SECONDS = 30
FENCE_FILE_BYTES = 512
READ_CHUNK_BYTES = 65536
MAX_READS_PER_STEP = 64
MAX_PONGS_PER_STEP = 8
# Each of these is the budget of a whole operation, not of one socket call.
CONNECT_SECONDS = 10.0  # TCP, TLS and the WebSocket upgrade
CALL_SECONDS = 8.0  # one renewal call
ACQUIRE_SECONDS = 21.0  # one acquire call: a cold server start takes seconds
SEND_SECONDS = 1.0  # all the sends of one socket operation together
CLOSE_SECONDS = 1.0
WS_PATH = "/a2a/ws"
WS_ENV = "COHORTED_ALERT_SOCKET"
SOCKET_PING_SECONDS = 25.0
SOCKET_PONG_SECONDS = 10.0
# `hello` to `ready`: the server waits up to 5 s for the hello and up to 8 s for its renewal.
SOCKET_READY_SECONDS = 12.0
# After a refused upgrade: the wait before the next try, then the last one again.
WS_REFUSED_SECONDS = (300, 900, 1800)
WS_RECONNECT_SECONDS = (0.2, 2.0)  # the random wait after a planned end or the first lost socket
WS_RETRY_SECONDS = 5.0  # after the second lost socket in a row; the third counts as a refusal
WS_FAILURE_LIMIT = 3
WS_STEADY_SECONDS = 20.0  # a socket open this long was a good one
RING_SPACING_SECONDS = 10.0
RING_EMPTY_LIMIT = 30
HOUR_SECONDS = 3600.0
# The wait after each failed channel that never reached `ws_opened`, then the last one again. A
# channel that stays up for SOCKET_STEADY_SECONDS starts the schedule again.
SOCKET_RETRY_SECONDS = (60, 120, 300, 600)
SOCKET_STEADY_SECONDS = 60.0
# Two renewals are never closer than this, whatever the server or the host asks for.
RENEW_FLOOR_SECONDS = 5.0
DIAGNOSTIC_FILE_BYTES = 4096
# The only line ever handed to `report`. It holds nothing from the server.
DIAGNOSTIC_TLS = "Cohorted.ai doorbell: the TLS connection failed."
_DIAGNOSTIC_LINES = (DIAGNOSTIC_TLS,)
# The replay kinds the host asks for, in the order they run. A ring comes after them.
_REPLAY_ORDER = ("join", "behind", "more")

_CONTINUATION = 0x0
_TEXT = 0x1
_CLOSE = 0x8
_PING = 0x9
_PONG = 0xA
_DATA_OPCODES = frozenset({_CONTINUATION, _TEXT})
_CONTROL_OPCODES = frozenset({_CLOSE, _PING, _PONG})
_ACCEPTED_OPCODES = _DATA_OPCODES | _CONTROL_OPCODES
_FIN = 0x80
_RSV_MASK = 0x70
_OPCODE_MASK = 0x0F
_MASK_BIT = 0x80
_LENGTH_MASK = 0x7F
_LENGTH_16 = 126
_LENGTH_64 = 127
_MAX_SHORT_LENGTH = 0xFFFF
_CLOSE_NORMAL = 1000
_RPC_ID = 1
_RENEW_LISTENER = "CohortedRenewListener"
_ACQUIRE_LISTENER = "CohortedAcquireListener"
_WAIT_STATUSES = (429, 503)

_FENCE = re.compile(r"[0-9a-f-]{36}")
_STATUS_LINE = re.compile(r"HTTP/1\.1 101(?: .*)?")
_HTTP_STATUS = re.compile(r"HTTP/1\.[01] ([0-9]{3})(?: .*)?")
_BYE_PLANNED = "time_up"
_CREDENTIAL = re.compile(r"acl_[A-Za-z0-9_-]{8}_[A-Za-z0-9_-]{43}")
_RETRY_AFTER = re.compile(r"[0-9]{1,10}")
# A fence owner text: printable ASCII, at most 80 characters (the host's pid and start time).
_OWNER = re.compile(r"[\x20-\x7e]{1,80}")

_MSG_HANDSHAKE = "The server refused the WebSocket handshake."
_MSG_PROTOCOL = "The server sent a WebSocket frame this client refuses."
_MSG_RESPONSE = "Invalid Cohorted.ai response."
_MSG_SIZE = "Cohorted.ai response exceeds size limit."
_MSG_FENCE = "Invalid listener fence."
_MSG_OWNER = "Invalid fence owner."
_MSG_SECONDS = "Invalid time limit."
_MSG_CREDENTIAL = "Listener credential has an invalid format."
# The next two are `listener.py`'s texts: `reconnect.classify` matches on texts like these.
_MSG_LEASE = "Invalid listener lease."
_MSG_UNCONFIRMED = "Listener lease could not be confirmed."

_T = TypeVar("_T")


class SocketRefused(Refused):
    """The upgrade got an HTTP status other than 101: a server with no socket, or with it off."""

    def __init__(self, status: int) -> None:
        super().__init__(_MSG_HANDSHAKE)
        self.status = status


class LeaseConflict(listener.LeaseConflict):
    """HTTP 409: another listener holds the lease. `retry_after` is the number of seconds the
    server asks the host to wait, or None when it asked for none that can be used.
    """

    status = 409

    def __init__(self, retry_after: int | None = None) -> None:
        super().__init__("Cohorted.ai request failed (HTTP 409).")
        self.retry_after = retry_after


class Lease(NamedTuple):
    """A confirmed lease. `deadline` is on the `time.monotonic` clock."""

    fence: str
    deadline: float
    max_version: int

    def __repr__(self) -> str:
        """Without the fence."""
        return f"Lease(deadline={self.deadline!r}, max_version={self.max_version!r})"


class RingBudget:
    """Plan 5.7: ring-triggered replays at least 10 s apart; 30 empty ones per hour, then none.

    The host calls `may_replay` for a ring, before a ring-triggered replay, and `replayed` after
    it. A ring refused only by the spacing is kept: the host calls `release` from its loop, which
    is True once when that replay may run. Only replays that come back empty count toward the
    hourly limit. Once the limit is reached, rings are ignored for one hour, and the host polls
    at its normal cadence meanwhile.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: float | None = None
        self._empty: deque[float] = deque()
        self._ignored_until: float | None = None
        self._pending = False

    def may_replay(self) -> bool:
        now = self._clock()
        if self._ignored_until is not None:
            if now < self._ignored_until:
                return False
            self._ignored_until = None
        self._pending = self._last is not None and now - self._last < RING_SPACING_SECONDS
        return not self._pending

    @property
    def ignoring(self) -> bool:
        """True while rings are ignored after 30 empty ring replays. It changes nothing."""
        return self._ignored_until is not None and self._clock() < self._ignored_until

    def release(self) -> bool:
        return self._pending and self.may_replay()

    def forget(self) -> None:
        """Forget a ring kept by the spacing. The spacing and the hourly limit stay."""
        self._pending = False

    def replayed(self, *, empty: bool) -> None:
        now = self._clock()
        self._last = now
        if not empty:
            return
        self._empty.append(now)
        while self._empty and now - self._empty[0] >= HOUR_SECONDS:
            self._empty.popleft()
        if len(self._empty) >= RING_EMPTY_LIMIT:
            self._ignored_until = now + HOUR_SECONDS
            self._empty.clear()
            self._pending = False


class PushLink:
    """The push state of one listen run (plan 6.2 and B8-16 to B8-21). Bookkeeping only.

    The host does every call and every socket operation, and reports each result here. Choose
    acquire only when `fence is None`. Choose renew whenever a fence is held, even after the
    deadline: `expire` keeps the fence. `drop` is for a server refusal or a release only.
    """

    def __init__(
        self, clock: Callable[[], float] = time.monotonic, *, sockets: bool | None = None
    ) -> None:
        self._clock = clock
        self.fence: str | None = None
        self.deadline = 0.0
        self.max_version = 1
        # `sockets` is for tests; None reads `COHORTED_ALERT_SOCKET` (anything but 0 or off is on).
        self._sockets = (
            os.environ.get(WS_ENV, "1").strip().lower() not in ("0", "off")
            if sockets is None
            else sockets
        )
        self._ws_not_before = 0.0
        self._ws_refusals = 0
        self._ws_failures = 0
        self._ws_open = False
        self._ws_trying = False
        self._rng = random.Random()  # noqa: S311 - jitter, not security
        self.rings = RingBudget(clock)
        self.conflict_waited = False
        self._renew_at = 0.0
        self._last_renewal: float | None = None
        self._next_open = 0.0
        self._open_since: float | None = None
        self._failures = 0
        self._allowance = True
        self._requested: set[str] = set()
        self._ring_wanted = False

    def __repr__(self) -> str:
        """Without the fence."""
        return (
            f"PushLink(live={self.lease_live()!r}, deadline={self.deadline!r}, "
            f"max_version={self.max_version!r}, open={self._open_since is not None!r})"
        )

    def lease_live(self) -> bool:
        return self.fence is not None and self._clock() < self.deadline

    def took(self, lease: Lease) -> None:
        """After an acquire. An acquire is not a renewal, so the first renewal is due at once."""
        self.fence = lease.fence
        self.deadline = lease.deadline
        self.max_version = lease.max_version
        self.conflict_waited = False
        self._renew_at = self._clock()
        self._last_renewal = None

    def renewed(self, lease: Lease) -> None:
        """After a renewal. The lease renews again at its deadline, and the host's margin decides
        when that is.
        """
        self.fence = lease.fence
        self.deadline = lease.deadline
        self.max_version = lease.max_version
        self._last_renewal = self._clock()
        self._renew_at = self.deadline

    def renewal_due(self, margin: float) -> bool:
        """False without a fence. Otherwise due once the earlier of the cadence and the deadline
        less `margin` has come, and never closer than the renewal floor to the last renewal.
        """
        if self.fence is None:
            return False
        due = min(self._renew_at, self.deadline - margin)
        if self._last_renewal is not None:
            due = max(due, self._last_renewal + RENEW_FLOOR_SECONDS)
        return self._clock() >= due

    def renew_now(self) -> None:
        """The next renewal is due at once (the renewal floor still applies)."""
        self._renew_at = self._clock()

    def drop(self) -> None:
        """A lost or released lease: a server refusal, or a release. Clears the replay requests."""
        self.fence = None
        self.deadline = 0.0
        self._requested.clear()
        self._ring_wanted = False
        self.rings.forget()

    def expire(self) -> None:
        """The deadline passed on the local clock. The fence is kept (a renewal may still hold
        it), and the next renewal is due at once.
        """
        self.deadline = 0.0
        self._renew_at = self._clock()

    def ws_wanted(self) -> bool:
        """True while the server's own socket is not held off by a refusal."""
        return self._sockets and self._clock() >= self._ws_not_before

    def _can_open(self) -> bool:
        return (
            self.lease_live()
            and not self.rings.ignoring
            and self._open_since is None
            and self._clock() >= self._next_open
        )

    def ws_due(self) -> bool:
        """A socket to the server may be opened now (`open_alerts` tries it first)."""
        return self.ws_wanted() and self._can_open()

    def socket_due(self) -> bool:
        return self.ws_due()

    def ws_try(self) -> float:
        """An upgrade starts. Returns the link's time for `ws_opened`. Until the attempt ends in
        `ws_opened`, the host's own `socket_failed` for it adds no wait of its own.
        """
        self._ws_trying = True
        return self._clock()

    def ws_opened(self, started: float) -> None:
        """The socket is ready. The server renewed the lease as a plain 30 s one at the hello, so
        the local end is no later than that.
        """
        self._ws_open = True
        self._ws_trying = False
        self.deadline = min(self.deadline, started + PLAIN_LEASE_SECONDS - 1)

    def ws_refused(self) -> None:
        """The server answered the upgrade with an HTTP status: wait minutes before the next try."""
        self._ws_failures = 0
        step = min(self._ws_refusals, len(WS_REFUSED_SECONDS) - 1)
        self._ws_not_before = self._clock() + WS_REFUSED_SECONDS[step]
        self._ws_refusals += 1
        self._ws_trying = True

    def ws_failed(self) -> None:
        """A socket did not open, or an open one was lost. The first time the next open is 0.2 to
        2 s away, the second time 5 s; the third in a row counts as a refusal.
        """
        self._ws_trying = True
        self._ws_failures += 1
        if self._ws_failures >= WS_FAILURE_LIMIT:
            self.ws_refused()
            self._ws_trying = True
            return
        wait = (
            self._rng.uniform(*WS_RECONNECT_SECONDS) if self._ws_failures == 1 else WS_RETRY_SECONDS
        )
        self._next_open = self._clock() + wait

    def opened(self) -> None:
        """A socket is ready: its open time is recorded and the join replay is requested."""
        self._open_since = self._clock()
        self.request_replay("join")

    def steady(self) -> None:
        """Called on each loop turn while a channel is open. After `SOCKET_STEADY_SECONDS` open,
        the channel backoff starts again and the one `expired` allowance comes back.
        """
        if self._open_since is None:
            return
        if self._clock() - self._open_since >= SOCKET_STEADY_SECONDS:
            self._failures = 0
            self._allowance = True
        if self._ws_open and self._clock() - self._open_since >= WS_STEADY_SECONDS:
            self._ws_failures = 0
            self._ws_refusals = 0

    def socket_failed(self) -> None:
        """The channel is gone. A lost socket sets its own wait (`ws_failed`); a channel that never
        reached `ws_opened` waits one step of the backoff schedule.
        """
        self._open_since = None
        lost, self._ws_open = self._ws_open, False
        if lost:
            self.ws_failed()  # an open socket was lost
        if lost or self._ws_trying:
            self._ws_trying = False  # `ws_failed` or `ws_refused` has set the wait
            return
        step = min(self._failures, len(SOCKET_RETRY_SECONDS) - 1)
        self._next_open = self._clock() + SOCKET_RETRY_SECONDS[step]
        self._failures += 1

    def channel_closed_cleanly(self) -> None:
        """The host closed the channel for a planned reason: no backoff."""
        self._open_since = None
        self._ws_open = False

    def events(self, kinds: list[str]) -> str:
        """Act on the channel's events from one `step`. Returns "", "renew" or "close"; "close"
        wins. `ring` asks for a replay, `closed` is a failed channel, `bye` is the server's own
        socket ending at its time limit (a planned close: the next socket opens after 0.2 to 2 s;
        a bye within `WS_STEADY_SECONDS` of the open counts as a lost socket), and `expired`
        renews at once once, then is treated as a failed channel. A `Socket` gives only `ring` and
        `bye`; the host's scripted channels still give the other two.
        """
        result = ""
        for kind in kinds:
            if kind == "ring":
                if self.rings.may_replay():
                    self._ring_wanted = True
            elif kind == "closed":
                self.socket_failed()
                return "close"
            elif kind == "bye":
                since = self._open_since
                if since is not None and self._clock() - since < WS_STEADY_SECONDS:
                    self.socket_failed()  # a bye this early is no planned end: no reconnect storm
                    return "close"
                self._ws_open = False
                self._ws_failures = 0
                self._next_open = self._clock() + self._rng.uniform(*WS_RECONNECT_SECONDS)
                return "close"
            elif kind == "expired":
                if not self._allowance:
                    self.socket_failed()
                    return "close"
                self._allowance = False
                self.renew_now()
                self._next_open = self._clock()
                result = "renew"
        return result

    def request_replay(self, kind: str) -> None:
        self._requested.add(kind)

    def replay_due(self) -> str | None:
        """The first requested replay of `_REPLAY_ORDER`, then a ring, else None. A ring stays
        due until `replayed`, so a failed replay does not lose it.
        """
        for kind in _REPLAY_ORDER:
            if kind in self._requested:
                return kind
        if self.rings.release():
            self._ring_wanted = True
        return "ring" if self._ring_wanted else None

    def replayed(self, kind: str, *, events: int, limit: int) -> None:
        """A replay ran. A ring feeds the hourly budget; a full page asks for one more replay."""
        self._requested.discard(kind)
        if kind == "ring":
            self._ring_wanted = False
            self.rings.replayed(empty=events == 0)
        if events == limit:
            self._requested.add("more")


def default_context() -> ssl.SSLContext:
    """Certificate and hostname verification on, from the system trust store."""
    return ssl.create_default_context()


def _short_text(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_TIMESTAMP_CHARS


def _report(report: Callable[[str], None] | None, line: str) -> None:
    """Hand the fixed line to the host. A failing `report` changes nothing."""
    if report is not None:
        with suppress(Exception):
            report(line)


def _run(action: Callable[[], _T], report: Callable[[str], None] | None = None) -> _T:
    """Run socket work. A socket, TLS, timeout or HTTP failure becomes one fixed refusal, raised
    outside any `except` block, so it carries no context from the original error. Any other
    exception is a fault in the program and is not caught. A TLS failure is also reported.
    """
    tls_failed = False
    try:
        return action()
    except ssl.SSLError as error:
        # A peer that just drops the connection is an ordinary lost socket.
        tls_failed = not (
            isinstance(error, ssl.SSLEOFError) or isinstance(error, ssl.SSLZeroReturnError)  # noqa: SIM101
        )
    except (OSError, http.client.HTTPException):
        pass
    if tls_failed:
        _report(report, DIAGNOSTIC_TLS)
    raise ListenerFailure("connection_failed")


def _limit(value: float | None, default: float) -> float:
    """A host's time in seconds, or `default` for None. A host may only shorten a time."""
    if value is None:
        return default
    # NaN and infinity fail the range check. A bool is not a time.
    if type(value) not in (int, float) or not 0 < value <= default:
        raise ValueError(_MSG_SECONDS)
    return value


def _left(deadline: float) -> float:
    """The seconds left of one operation's budget."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _mask(payload: bytes, key: bytes) -> bytes:
    return bytes(byte ^ key[index & 3] for index, byte in enumerate(payload))


def encode_frame(opcode: int, payload: bytes) -> bytes:
    """One final, masked client frame (RFC 6455 section 5.2). Clients always mask."""
    if len(payload) > MAX_FRAME_BYTES or (
        opcode in _CONTROL_OPCODES and len(payload) > MAX_CONTROL_BYTES
    ):
        raise Refused(_MSG_PROTOCOL)
    size = len(payload)
    if size < _LENGTH_16:
        header = bytes([_FIN | opcode, _MASK_BIT | size])
    elif size <= _MAX_SHORT_LENGTH:
        header = bytes([_FIN | opcode, _MASK_BIT | _LENGTH_16]) + struct.pack(">H", size)
    else:
        header = bytes([_FIN | opcode, _MASK_BIT | _LENGTH_64]) + struct.pack(">Q", size)
    key = os.urandom(4)
    return header + key + _mask(payload, key)


class FrameReader:
    """Turns socket bytes into complete messages, keeping a partial frame between reads.

    Refused (never buffered): reserved bits, unknown or binary opcodes, a masked server frame, a
    control frame that is fragmented or over 125 bytes, a length over 64 KiB (16 KiB for the
    server's own socket; checked from the header, before any payload is waited for), a message
    over 256 KiB, a continuation with no start, and text that is not UTF-8.
    """

    def __init__(self, limit: int = MAX_FRAME_BYTES) -> None:
        self._limit = limit
        self._buffer = bytearray()
        self._fragments = bytearray()
        self._fragmenting = False

    def feed(self, data: bytes) -> None:
        self._buffer.extend(data)

    def frames(self) -> list[tuple[int, bytes]]:
        """Complete control frames and data messages, in arrival order, as (opcode, payload)."""
        out: list[tuple[int, bytes]] = []
        while True:
            frame = self._take()
            if frame is None:
                return out
            fin, opcode, payload = frame
            if opcode in _CONTROL_OPCODES:
                out.append((opcode, payload))
            else:
                self._add_fragment(fin, opcode, payload, out)

    def _take(self) -> tuple[bool, int, bytes] | None:
        buffer = self._buffer
        if len(buffer) < 2:  # noqa: PLR2004 - the two fixed header bytes
            return None
        first, second = buffer[0], buffer[1]
        opcode = first & _OPCODE_MASK
        if first & _RSV_MASK or opcode not in _ACCEPTED_OPCODES:
            raise Refused(_MSG_PROTOCOL)
        if second & _MASK_BIT:
            raise Refused(_MSG_PROTOCOL)
        header, length = self._length(buffer, second)
        if header is None:
            return None
        if length > self._limit:
            raise Refused(_MSG_PROTOCOL)
        if opcode in _CONTROL_OPCODES and (not first & _FIN or length > MAX_CONTROL_BYTES):
            raise Refused(_MSG_PROTOCOL)
        if len(buffer) < header + length:
            return None
        payload = bytes(buffer[header : header + length])
        del buffer[: header + length]
        return bool(first & _FIN), opcode, payload

    @staticmethod
    def _length(buffer: bytearray, second: int) -> tuple[int | None, int]:
        """(header size, payload length), or (None, 0) while the length bytes are incomplete."""
        marker = second & _LENGTH_MASK
        if marker < _LENGTH_16:
            return 2, marker
        if marker == _LENGTH_16:
            if len(buffer) < 4:  # noqa: PLR2004 - two-byte header plus a 16-bit length
                return None, 0
            return 4, struct.unpack(">H", bytes(buffer[2:4]))[0]
        if len(buffer) < 10:  # noqa: PLR2004 - two-byte header plus a 64-bit length
            return None, 0
        return 10, struct.unpack(">Q", bytes(buffer[2:10]))[0]

    def _add_fragment(
        self, fin: bool, opcode: int, payload: bytes, out: list[tuple[int, bytes]]
    ) -> None:
        if opcode == _CONTINUATION:
            if not self._fragmenting:
                raise Refused(_MSG_PROTOCOL)
        elif self._fragmenting:
            raise Refused(_MSG_PROTOCOL)
        else:
            self._fragmenting = True
        if len(self._fragments) + len(payload) > MAX_MESSAGE_BYTES:
            raise Refused(_MSG_PROTOCOL)
        self._fragments.extend(payload)
        if not fin:
            return
        message = bytes(self._fragments)
        self._fragments = bytearray()
        self._fragmenting = False
        try:
            message.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused(_MSG_PROTOCOL) from None
        out.append((_TEXT, message))


class Socket:
    """The server's own alert socket (`/a2a/ws`), non-blocking. The host calls `step` from its own
    loop.

    Events from `step`: `ring` (a delivery may be waiting) and `bye` (the server ended the socket
    at its time limit: the host closes it and opens another soon, with no back-off). Every other
    end raises `ListenerFailure("connection_failed")`: a lost connection, a missed `pong`, a `bye`
    with another reason, or a frame this client refuses (at most 16 KiB, text only). A frame that
    is not a known message is ignored. `close` sends the close frame, which answers the server's.
    """

    def __init__(
        self,
        tls: socket.socket,
        leftover: bytes,
        clock: Callable[[], float],
        *,
        ping_seconds: float | None = None,
        pong_seconds: float | None = None,
        report: Callable[[str], None] | None = None,
    ) -> None:
        self._beat_every = _limit(ping_seconds, SOCKET_PING_SECONDS)
        self._beat_wait = _limit(pong_seconds, SOCKET_PONG_SECONDS)
        self._tls = tls
        self._clock = clock
        self._report = report
        self._send_left = SEND_SECONDS
        self._reader = FrameReader(MAX_SOCKET_FRAME_BYTES)
        self._reader.feed(leftover)
        self._events: list[str] = []
        self._beat_ref: str | None = None
        self._beat_due = 0.0
        self._next_beat = clock() + self._beat_every
        self._pongs = 0
        self._ended = False  # the server said bye before it closed
        self._ready = False
        self._open = True
        tls.setblocking(False)
        # Not `select.select`, which fails for a descriptor of 1024 or more.
        self._selector = selectors.DefaultSelector()
        self._selector.register(tls, selectors.EVENT_READ)

    def step(self, timeout: float = 0.0) -> list[str]:
        """Read what has arrived, waiting at most `timeout` seconds, and return the new events."""
        return self._guarded(lambda: self._collect(timeout))

    def hello(self, tenant: str, fence: str, seconds: float) -> None:
        """Send the hello and wait for `ready`; a refusal or a missing reply raises."""
        self._guarded(lambda: self._hello(tenant, fence, time.monotonic() + seconds))

    def close(self) -> None:
        """Send a normal close and drop the socket. Never waits for the server's reply."""
        self._shut(CLOSE_SECONDS)

    def _shut(self, send_seconds: float) -> None:
        if self._open:
            self._open = False
            if send_seconds > 0:
                with suppress(OSError, ValueError):
                    self._tls.settimeout(send_seconds)
                    self._tls.sendall(encode_frame(_CLOSE, struct.pack(">H", _CLOSE_NORMAL)))
        self._selector.close()
        with suppress(OSError):
            self._tls.close()

    def _guarded(self, action: Callable[[], _T]) -> _T:
        """Run one socket operation, with one send budget. A failure closes the socket with what
        is left of that budget, and a protocol violation becomes the same `connection_failed` as a
        lost socket.
        """
        self._send_left = SEND_SECONDS
        try:
            return _run(action, self._report)
        except ListenerFailure:
            self._shut(min(CLOSE_SECONDS, self._send_left))
            raise
        except Refused:
            pass
        self._shut(min(CLOSE_SECONDS, self._send_left))
        raise ListenerFailure("connection_failed")

    def _hello(self, tenant: str, fence: str, deadline: float) -> None:
        frame = {"t": "hello", "tenant": tenant, "fence": fence}
        self._write(encode_frame(_TEXT, json.dumps(frame, separators=(",", ":")).encode("utf-8")))
        while not self._ready:
            self._pump(min(0.5, _left(deadline)))

    def _collect(self, timeout: float) -> list[str]:
        # An event seen during the hello is returned at once.
        self._pump(0.0 if self._events else timeout)
        events, self._events = self._events, []
        return events

    def _pump(self, wait: float) -> None:
        if not self._open:
            raise ListenerFailure("connection_failed")
        self._pongs = 0
        seen = len(self._events)
        self._drain()  # frames already buffered
        wait = 0.0 if len(self._events) > seen else self._budget(wait)
        pending = self._tls.pending() if isinstance(self._tls, ssl.SSLSocket) else 0
        if wait > 0 and not pending:
            self._selector.select(wait)
        self._read_available()
        # After the reads: a reply that has arrived counts, however late the host steps.
        self._heartbeat()

    def _budget(self, wait: float) -> float:
        due = self._beat_due if self._beat_ref is not None else self._next_beat
        return max(0.0, min(wait, due - self._clock()))

    def _read_available(self) -> None:
        """Read until the socket has no complete TLS record left, up to a bound per step."""
        for _ in range(MAX_READS_PER_STEP):
            try:
                data = self._tls.recv(READ_CHUNK_BYTES)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                return
            if not data:
                raise ListenerFailure("connection_failed")
            self._reader.feed(data)
            self._drain()

    def _heartbeat(self) -> None:
        now = self._clock()
        if self._beat_ref is not None:
            if now >= self._beat_due:
                raise ListenerFailure("connection_failed")
            return
        if now >= self._next_beat:
            self._beat_ref = self._beat()
            self._beat_due = now + self._beat_wait
            self._next_beat = now + self._beat_every

    def _beat(self) -> str:
        """Send one ping and return the reply it waits for."""
        self._write(encode_frame(_TEXT, b'{"t":"ping"}'))
        return "ping"

    def _drain(self) -> None:
        for opcode, payload in self._reader.frames():
            if opcode == _PING:
                # RFC 6455 lets a client answer only some of a run of pings.
                if self._pongs < MAX_PONGS_PER_STEP:
                    self._pongs += 1
                    self._write(encode_frame(_PONG, payload))
            elif opcode == _CLOSE:
                if not self._ended:
                    raise ListenerFailure("connection_failed")  # `close` answers it
            elif opcode == _TEXT:
                self._dispatch(payload)

    def _dispatch(self, payload: bytes) -> None:
        try:
            message = json.loads(payload)
        except (ValueError, RecursionError):
            return
        kind = message.get("t") if isinstance(message, dict) else None
        if kind == "ready":
            self._ready = True
        elif kind == "ring":
            self._add_event("ring")
        elif kind == "pong":
            self._beat_ref = None
        elif kind == "bye":
            if message.get("reason") != _BYE_PLANNED:
                raise ListenerFailure("connection_failed")
            self._ended = True
            self._add_event("bye")

    def _add_event(self, kind: str) -> None:
        if kind not in self._events:  # a flood of rings is one
            self._events.append(kind)

    def _write(self, data: bytes) -> None:
        """One send, within what is left of the operation's send budget; the socket then returns
        to non-blocking.
        """
        if self._send_left <= 0:
            raise TimeoutError
        started = time.monotonic()
        self._tls.settimeout(self._send_left)
        try:
            self._tls.sendall(data)
        finally:
            self._send_left -= time.monotonic() - started
            with suppress(OSError):
                self._tls.setblocking(False)


def _tcp_connect(address: tuple[str, int], deadline: float) -> socket.socket:
    """`socket.create_connection`, with one deadline over all of a name's addresses."""
    host, port = address
    for family, kind, protocol, _, target in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        sock = None
        try:
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(_left(deadline))
            sock.connect(target)
        except OSError:
            if sock is not None:
                sock.close()
        else:
            return sock
    raise OSError


def _tls_connect(
    address: tuple[str, int], server_name: str, context: ssl.SSLContext, deadline: float
) -> ssl.SSLSocket:
    raw = _tcp_connect(address, deadline)
    try:
        raw.settimeout(_left(deadline))
        return context.wrap_socket(raw, server_hostname=server_name)
    except BaseException:
        raw.close()
        raise


def _read_handshake(
    tls: socket.socket, key: str, deadline: float, *, statuses: bool = False
) -> bytes:
    """Read the 101 response, check it, and return any frame bytes that arrived with it. With
    `statuses` (the server's own socket), another HTTP status is a `SocketRefused`.
    """
    data = bytearray()
    while b"\r\n\r\n" not in data:
        if len(data) > MAX_HANDSHAKE_BYTES:
            raise Refused(_MSG_HANDSHAKE)
        tls.settimeout(_left(deadline))
        chunk = tls.recv(READ_CHUNK_BYTES)
        if not chunk:
            raise OSError
        data.extend(chunk)
    head, _, leftover = bytes(data).partition(b"\r\n\r\n")
    if len(head) > MAX_HANDSHAKE_BYTES:
        raise Refused(_MSG_HANDSHAKE)
    lines = head.decode("iso-8859-1").split("\r\n")
    if _STATUS_LINE.fullmatch(lines[0]) is None:
        status = _HTTP_STATUS.fullmatch(lines[0]) if statuses else None
        raise SocketRefused(int(status[1])) if status else Refused(_MSG_HANDSHAKE)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if not separator:
            raise Refused(_MSG_HANDSHAKE)
        headers[name.strip().lower()] = value.strip()
    accept = base64.b64encode(
        hashlib.sha1((key + WEBSOCKET_GUID).encode("ascii")).digest()  # noqa: S324 - RFC 6455 accept
    ).decode("ascii")
    if (
        headers.get("upgrade", "").lower() != "websocket"
        or "upgrade" not in headers.get("connection", "").lower()
        or headers.get("sec-websocket-accept") != accept
        # Neither was asked for.
        or "sec-websocket-extensions" in headers
        or "sec-websocket-protocol" in headers
    ):
        raise Refused(_MSG_HANDSHAKE)
    return leftover


def _ws_request(endpoint: Endpoint, credential: str, key: str) -> bytes:
    """The upgrade. The credential goes in the header only: never in the address."""
    default_port = HTTPS_PORT if endpoint.tls else 80
    shown = endpoint.host if endpoint.port == default_port else f"{endpoint.host}:{endpoint.port}"
    return (
        f"GET {WS_PATH} HTTP/1.1\r\n"
        f"Host: {shown}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Authorization: Bearer {credential}\r\n\r\n"
    ).encode("ascii")


def open_socket(
    endpoint: Endpoint,
    credential: str,
    tenant: str,
    fence: str,
    *,
    context: ssl.SSLContext | None = None,
    connect_seconds: float = CONNECT_SECONDS,
    ready_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    ping_seconds: float | None = None,
    pong_seconds: float | None = None,
    report: Callable[[str], None] | None = None,
) -> Socket:
    """Open the server's alert socket for a held lease: TLS (plain TCP for the loopback server),
    the upgrade with `Authorization: Bearer <credential>`, then `hello` and `ready`.

    The credential and the fence are checked before any socket is opened. TCP, TLS and the upgrade
    share one `connect_seconds` budget; the hello has its own `ready_seconds`. An HTTP answer other
    than 101 raises `SocketRefused` (with its `status`); every other failure raises
    `ListenerFailure("connection_failed")`. No text holds the credential or the fence. `report`
    gets one fixed line for a TLS failure. `context` is for tests: a host never passes it.
    """
    beats = (_limit(ping_seconds, SOCKET_PING_SECONDS), _limit(pong_seconds, SOCKET_PONG_SECONDS))
    wait = _limit(ready_seconds, SOCKET_READY_SECONDS)
    try:
        return _open_socket(
            endpoint,
            credential,
            tenant,
            fence,
            context,
            connect_seconds,
            wait,
            clock,
            beats,
            report,
        )
    except (SocketRefused, ListenerFailure):
        raise
    except Refused:
        pass
    raise ListenerFailure("connection_failed")


def _open_socket(
    endpoint: Endpoint,
    credential: str,
    tenant: str,
    fence: str,
    context: ssl.SSLContext | None,
    connect_seconds: float,
    ready_seconds: float,
    clock: Callable[[], float],
    beats: tuple[float, float],
    report: Callable[[str], None] | None,
) -> Socket:
    if not isinstance(credential, str) or _CREDENTIAL.fullmatch(credential) is None:
        raise Refused(_MSG_CREDENTIAL)
    _fenced(tenant, fence)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    deadline = time.monotonic() + connect_seconds
    address = (endpoint.host, endpoint.port)
    raw = _run(
        lambda: (
            _tls_connect(address, endpoint.host, context or default_context(), deadline)
            if endpoint.tls
            else _tcp_connect(address, deadline)
        ),
        report,
    )
    try:

        def upgrade() -> bytes:
            raw.settimeout(_left(deadline))
            raw.sendall(_ws_request(endpoint, credential, key))
            return _read_handshake(raw, key, deadline, statuses=True)

        leftover = _run(upgrade, report)
        channel = _run(
            lambda: Socket(
                raw, leftover, clock, ping_seconds=beats[0], pong_seconds=beats[1], report=report
            ),
            report,
        )
        try:
            channel.hello(tenant, fence, ready_seconds)
        except BaseException:
            channel.close()
            raise
    except BaseException:
        raw.close()
        raise
    return channel


def open_alerts(
    link: PushLink,
    endpoint: Endpoint,
    credential: str,
    tenant: str,
    *,
    report: Callable[[str], None] | None = None,
    context: ssl.SSLContext | None = None,
    **options: Any,
) -> Socket:
    """Open the server's alert socket for the link's lease.

    A refused upgrade (any HTTP answer but 101) starts the link's wait of minutes. That, any other
    socket failure (after it is noted on the link), and a call with no socket due raise
    `ListenerFailure("connection_failed")`: the host polls meanwhile. Only `join_seconds` (the
    socket's time to `ready`) and `clock` of `options` are read. A socket that opens is noted with
    `link.ws_opened`: the host then calls `link.opened()`.
    """
    if not link.ws_due():
        raise ListenerFailure("connection_failed")
    started = link.ws_try()
    try:
        found = open_socket(
            endpoint,
            credential,
            tenant,
            link.fence or "",
            context=context,
            ready_seconds=options.get("join_seconds"),
            clock=options.get("clock", time.monotonic),
            report=report,
        )
    except SocketRefused:
        link.ws_refused()
    except ListenerFailure:
        link.ws_failed()
        raise
    else:
        link.ws_opened(started)
        return found
    raise ListenerFailure("connection_failed")


class _DeadlineReader(io.RawIOBase):
    """The reads of one HTTP response, all against the call's single deadline."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        # Through `makefile`, so closing the connection leaves the response readable.
        self._raw = sock.makefile("rb", 0)
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: object) -> int | None:
        left = self._deadline - time.monotonic()
        if left <= 0:
            with suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)
            raise TimeoutError
        self._sock.settimeout(left)
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _DeadlineSocket:
    """All that `http.client.HTTPResponse` asks of a socket."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, *_: object, **__: object) -> io.BufferedReader:
        return io.BufferedReader(_DeadlineReader(self._sock, self._deadline))


class _Reply(NamedTuple):
    status: int
    ctype: str
    retry_after: str | None
    data: bytes


def _exchange(endpoint: Endpoint, body: str, headers: dict[str, str], seconds: float) -> _Reply:
    """One POST to `/a2a/v1` inside one budget of `seconds`. No redirect and no proxy."""
    deadline = time.monotonic() + seconds
    address = (endpoint.host, endpoint.port)
    context = default_context() if endpoint.tls else None
    connection = (
        http.client.HTTPSConnection(*address, context=context)
        if context is not None
        else http.client.HTTPConnection(*address)
    )
    try:
        sock = (
            _tls_connect(address, endpoint.host, context, deadline)
            if context is not None
            else _tcp_connect(address, deadline)
        )
        connection.sock = sock  # already connected: `request` does not connect again
        connection.response_class = lambda raw, *args, **kwargs: http.client.HTTPResponse(
            _DeadlineSocket(raw, deadline), *args, **kwargs
        )
        sock.settimeout(_left(deadline))
        connection.request("POST", "/a2a/v1", body, headers)
        try:
            response = connection.getresponse()
        # A malformed reply (L1): a lost connection, so the caller retries.
        except (ValueError, OverflowError):
            raise http.client.HTTPException() from None
        try:
            return _Reply(
                response.status,
                response.getheader("Content-Type", "").split(";")[0].strip(),
                response.getheader("Retry-After"),
                _read_reply(response),
            )
        finally:
            response.close()
    finally:
        connection.close()


def _read_reply(response: http.client.HTTPResponse) -> bytes:
    """The body, at most the size cap plus one byte. A malformed body (a bad chunk size) raises
    a `ValueError` inside `http.client`, or an `OverflowError` for a very large negative size on
    Python 3.13; that is a lost connection too, and nothing else is caught.
    """
    try:
        return response.read(MAX_RESPONSE_BYTES + 1)
    except (ValueError, OverflowError):
        raise http.client.HTTPException() from None


def _envelope(data: bytes) -> object:
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def _whole_seconds(value: str | None) -> int | None:
    """`Retry-After` as a positive number of whole seconds. An HTTP date or anything else: None."""
    if value is None or _RETRY_AFTER.fullmatch(value.strip()) is None:
        return None
    return int(value) or None


def _request_failed(status: int, retry_after: int | None) -> Refused:
    """The refusal `listener.py` raises for a status, so `reconnect.classify` reads it the same
    way, plus `status` and `retry_after`.
    """
    error = Refused(f"Cohorted.ai request failed (HTTP {status}).")
    error.status = status
    error.retry_after = retry_after
    return error


def _refused_status(method: str, reply: _Reply) -> Refused:
    """The refusal for a status other than 200. Only a 401's meaning depends on the method."""
    if reply.status == 401:  # noqa: PLR2004 - HTTP status
        return ListenerFailure(
            "credential_rejected" if method == _ACQUIRE_LISTENER else "lease_lost"
        )
    if reply.status in (403, 404):
        return ListenerFailure("access_denied")
    seconds = _whole_seconds(reply.retry_after)
    if reply.status == 409:  # noqa: PLR2004 - HTTP status
        # A longer wait than the longest this client accepts cannot be right, so it is not used.
        return LeaseConflict(None if seconds and seconds > MAX_WAIT_SECONDS else seconds)
    if reply.status not in _WAIT_STATUSES or seconds is None:
        return _request_failed(reply.status, None)
    return _request_failed(reply.status, min(seconds, MAX_WAIT_SECONDS))


def _call(
    endpoint: Endpoint,
    credential: str,
    method: str,
    params: dict[str, object],
    seconds: float,
) -> dict[str, object]:
    """One JSON-RPC call for the listener, returning its `result` object."""
    # Checked first: `http.client` puts a header it refuses into its exception text.
    if not isinstance(credential, str) or _CREDENTIAL.fullmatch(credential) is None:
        raise Refused(_MSG_CREDENTIAL)
    body = json.dumps({"jsonrpc": "2.0", "id": _RPC_ID, "method": method, "params": params})
    headers = {
        "Content-Type": "application/json",
        "A2A-Version": "1.0",
        "Authorization": f"Bearer {credential}",
    }
    reply = _run(lambda: _exchange(endpoint, body, headers, seconds))
    if reply.status != 200:  # noqa: PLR2004 - HTTP status
        raise _refused_status(method, reply)
    if len(reply.data) > MAX_RESPONSE_BYTES:
        raise Refused(_MSG_SIZE)
    envelope = _envelope(reply.data)
    if reply.ctype != "application/json":
        raise Refused(_MSG_RESPONSE)
    if (
        not isinstance(envelope, dict)
        or envelope.get("jsonrpc") != "2.0"
        or type(envelope.get("id")) is not int
        or envelope["id"] != _RPC_ID
        or "error" in envelope
        or not isinstance(envelope.get("result"), dict)
    ):
        raise Refused(_MSG_RESPONSE)
    return envelope["result"]


def _check_expiry(value: object) -> None:
    """The server's `expiresAt` must be an ISO 8601 time with a zone."""
    expiry = None
    if isinstance(value, str) and _short_text(value):
        with suppress(ValueError):
            expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if expiry is None or expiry.tzinfo is None:
        raise Refused(_MSG_LEASE)


def _leased_call(
    endpoint: Endpoint,
    credential: str,
    method: str,
    params: dict[str, object],
    seconds: float,
) -> Lease:
    """A call that answers with a lease: the confirmed lease.

    The deadline is the monotonic time before the request, plus the longest lease the server
    gives (30 s), less 1 s. `expiresAt` is checked but compared with no clock, and no
    `Date` header is read, so a wrong clock on either side cannot move the deadline. The server
    gives less only when the listener's authority is ending, and then it refuses the next call.
    A renewal must come back with the fence it sent.
    """
    started = time.monotonic()
    result = _call(endpoint, credential, method, params, seconds)
    fence = result.get("fence")
    if not isinstance(fence, str) or _FENCE.fullmatch(fence) is None:
        raise Refused(_MSG_LEASE)
    _check_expiry(result.get("expiresAt"))
    deadline = started + PLAIN_LEASE_SECONDS - 1
    if params.get("fence", fence) != fence:
        raise Refused(_MSG_UNCONFIRMED)
    version = result.get("maxDeliveryVersion")
    known = type(version) is int and version == listener.INPUT_WAKE_VERSION
    return Lease(fence, deadline, listener.INPUT_WAKE_VERSION if known else 1)


def _fenced(tenant: str, fence: str) -> dict[str, object]:
    if not isinstance(fence, str) or _FENCE.fullmatch(fence) is None:
        raise Refused(_MSG_FENCE)
    return {"tenant": tenant, "fence": fence}


def acquire(
    endpoint: Endpoint,
    credential: str,
    tenant: str,
    *,
    takeover: bool = False,
    seconds: float | None = None,
) -> Lease:
    """`CohortedAcquireListener`: (fence, deadline, max_version), as `listener.lease` returns. The
    deadline is at most 29 s ahead.

    Raises `LeaseConflict`, with `retry_after`, while another listener holds the lease.
    """
    params: dict[str, object] = {"tenant": tenant}
    if takeover:
        params["takeover"] = True
    seconds = _limit(seconds, ACQUIRE_SECONDS)
    return _leased_call(endpoint, credential, _ACQUIRE_LISTENER, params, seconds)


def renew_listener(
    endpoint: Endpoint,
    credential: str,
    tenant: str,
    *,
    fence: str,
    seconds: float | None = None,
) -> Lease:
    """`CohortedRenewListener`, the plain 30 s renewal. A 401 here is a lost lease."""
    params = _fenced(tenant, fence)
    seconds = _limit(seconds, CALL_SECONDS)
    return _leased_call(endpoint, credential, _RENEW_LISTENER, params, seconds)


def _fence_record(path: Path) -> dict[str, object] | None:
    """The parsed fence file, or None when it is missing, not private, or not a JSON object."""
    try:
        record = json.loads(read_private(path, FENCE_FILE_BYTES))
    except (OSError, Refused, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def load_fence(path: Path) -> str | None:
    """The saved fence, or None when the file is missing, not private, or malformed."""
    record = _fence_record(path)
    fence = record.get("fence") if record is not None else None
    if isinstance(fence, str) and _FENCE.fullmatch(fence) is not None:
        return fence
    return None


def load_fence_record(path: Path) -> tuple[str, str | None] | None:
    """The saved (fence, owner), or None. An owner is optional; a present owner that is not a
    valid owner text makes the whole record None, so no fence is adopted from it.
    """
    record = _fence_record(path)
    if record is None:
        return None
    fence = record.get("fence")
    if not isinstance(fence, str) or _FENCE.fullmatch(fence) is None:
        return None
    if "owner" not in record:
        return fence, None
    owner = record["owner"]
    if not isinstance(owner, str) or _OWNER.fullmatch(owner) is None:
        return None
    return fence, owner


def save_fence(path: Path, fence: str, *, owner: str | None = None) -> None:
    """Save the fence in the private state folder, mode 0600 (plan 6.2, `save_state`). `owner` is
    optional text of at most 80 printable ASCII characters: the host's pid and process start, never
    a secret.
    """
    if _FENCE.fullmatch(fence) is None:
        raise Refused(_MSG_FENCE)
    state: dict[str, object] = {"fence": fence}
    if owner is not None:
        if not isinstance(owner, str) or _OWNER.fullmatch(owner) is None:
            raise Refused(_MSG_OWNER)
        state["owner"] = owner
    save_state(path, state)


def forget_fence(path: Path) -> None:
    """Remove the fence file. A missing or unremovable file is not an error."""
    with suppress(OSError):
        path.unlink(missing_ok=True)


def generation_reset(page: object) -> str | None:
    """The new cursor of a generation reset: a page with `resetRequired` true, reason `generation`,
    no events and a valid cursor. Every other page returns None, and the host keeps its own
    handling.
    """
    if not isinstance(page, dict) or page.get("resetRequired") is not True:
        return None
    cursor = page.get("cursor")
    if page.get("resetReason") != "generation" or page.get("events") != []:
        return None
    return cursor if listener.cursor_valid(cursor) else None


def _append_diagnostic(path: Path, line: str) -> None:
    """Append one fixed line with a UTC time, to a private regular file owned by this user."""
    # O_NONBLOCK: a FIFO at this path must not hold the host's loop waiting for a reader.
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return
        text = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n".encode()
        if info.st_size + len(text) > DIAGNOSTIC_FILE_BYTES:
            os.ftruncate(fd, 0)
        os.write(fd, text)
    finally:
        os.close(fd)


def diagnostic_sink(path: Path) -> Callable[[str], None]:
    """A `report` function that writes the fixed diagnostic line to `path`. The line is written
    at most once per sink, and any other text is ignored. Nothing is raised.
    """
    written: set[str] = set()

    def report(line: str) -> None:
        if line not in _DIAGNOSTIC_LINES or line in written:
            return
        written.add(line)
        with suppress(OSError):
            _append_diagnostic(path, line)

    return report


def stoppable_wait(
    seconds: float,
    stopped: Callable[[], bool],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], object] = time.sleep,
) -> bool:
    """Wait `seconds` in slices of at most 1 s. Returns False as soon as `stopped()` is True, and
    True when the whole wait has passed.
    """
    end = clock() + seconds
    while not stopped():
        left = end - clock()
        if left <= 0:
            return True
        sleep(min(1.0, left))
    return False
