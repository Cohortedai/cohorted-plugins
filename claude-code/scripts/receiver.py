"""Opt-in live Desktop wake receiver for Cohorted.ai."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import random
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

MARKER_EVENT = "COHORTED_EVENT"
MARKER_FAILURE = "COHORTED_LISTENER_FAILURE"
HOSTED_ACQUIRE_FAILURE_REASON = "hosted_acquire_connection_failed"
REFERENCED_WAKE_GUIDANCE = "Fetch via a2a_fetch_delivery. Follow cohorted:inbox."
MAX_WAKE_BYTES = 512
LINE_LISTEN = "COHORTED_LISTEN"
LINE_STATUS = "COHORTED_STATUS"
LINE_STOP = "COHORTED_STOP"
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
SPOOL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}\.json")
OPERATION_NAME_RE = re.compile(r"[A-Za-z0-9:_-]{1,64}")
# Stop-hook timeout is 604800 s (the largest value `claude plugin validate` accepted), minus 60 s.
WAIT_SECONDS = 604800 - 60
POLL_SECONDS = 0.2
HEARTBEAT_SECONDS = 5
LEASE_STALE_SECONDS = 15
MAX_SPOOL = 64
SEEN_WINDOW = 1024
JOURNAL_MAX_LINES = 4096
JOURNAL_KEEP = 2048
MAX_WAKES_LIMIT = 1000
MAX_WAKES_PER_WINDOW = 6
WINDOW_SECONDS = 600
COOLDOWN_SECONDS = 5
MAX_INPUT = 65536
INPUT_DEADLINE = 5
MAX_SPOOL_FILE = 512
MAX_SESSIONS = 64
GC_AGE_SECONDS = 7 * 86400
STATE_MAX_BYTES = 1048576
MAX_FRAME_BYTES = 65536
DISPATCH_HISTORY = 64
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
FALLBACK_PROTOCOL = "2025-11-25"
BARE_OPERATIONS = frozenset({"listen", "status", "stop"})
COMMANDS = {
    "cohorted:listen": "listen",
    "cohorted:status": "status",
    "cohorted:stop": "stop",
}
SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
COUNTER_KEYS = (
    "received",
    "duplicates",
    "dispatch_attempted",
    "turn_observed",
    "discarded",
    "deferred",
    "rejected",
    "stale_resets",
)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
WINDOWS = os.name == "nt"
# A file another process holds can raise PermissionError on Windows only.
GONE_OR_HELD = (FileNotFoundError, PermissionError) if WINDOWS else (FileNotFoundError,)
BINARY = getattr(os, "O_BINARY", 0)
STOP_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)
)
WINDOWS_HOPS = frozenset({"bash", "sh", "cmd", "powershell", "pwsh", "py", "pymanager"})
WINDOWS_MAX_HOPS = 6
# Windows: the parent's start time, saved at launch, tells a dead parent from a reused pid.
_PARENT: dict = {"start": None}
DIR_MODE = 0o700
FILE_MODE = 0o600
LISTENER_KEY = Path(".claude") / "cohorted-listener-state" / "listener.key"
STATE_ROOT = "cohorted-listener-state"
# Read only by existence checks (plan 3.2): never opened, moved or deleted by the plugin.
OLD_STATE_ROOT = "collective-listener-state"
OLD_ROOT_HINT = (
    "An older listener folder (collective-listener-state) is still on disk. Enroll again under "
    "cohorted-listener-state. Issuing the new key ends the old one at once. Do not use Revoke. "
    "Delete the old folder once you no longer need a rollback."
)
WAKE_CAP_USAGE = "Use --max-wakes with a whole number from 1 to 1000."
LISTEN_USAGE = "Use /cohorted:listen [<tenant>] [--max-wakes <N>]."
SETUP_TOOL = "mcp__plugin_cohorted_cohorted__setup_request"
SETUP_DENY = "Type /cohorted:listen to start setup."
TENANT_BUSY_TEXT = "Stop listening in your other Claude Code sessions first."
ALREADY_CAP_TEXT = "Already listening. Stop listening first to change --max-wakes."
RECONNECTING_TEXT = "Reconnecting: listening resumes automatically."
ENROLLMENT_PARENT_DEPTH = 3
PS_PAIR = 2
RECEIVER_PATH = os.path.abspath(__file__)
# Set by SIGTERM or SIGHUP while a waiter runs (plan 5.3); the waiter then stops and releases.
_STOP_SIGNALS = {"seen": False}


class Busy(Exception):
    """Another process holds the session lock."""


class Refused(Exception):
    """A path or input was refused; the caller stays silent or prints a fixed reason."""


class HostedAcquireConnectionFailed(Refused):
    """The hosted acquisition did not return a usable response within its request budget."""


class StaleWaiter(Exception):
    """A hosted request finished after its waiter lost ownership."""


class ExpiredWaiter(StaleWaiter):
    """The current hosted waiter used its remaining lifetime during a request."""


# ---------------------------------------------------------------- filesystem helpers


def fsync_dir(path: Path) -> None:
    if WINDOWS:
        return
    fd = os.open(path, os.O_RDONLY | NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_private_dir(path: Path, chmod: bool = True) -> None:
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, DIR_MODE)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise Refused("not_a_directory")
    if WINDOWS:
        from listener import owned

        if not owned(info):
            raise Refused("not_a_directory")
    if (
        chmod
        and not WINDOWS
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) != DIR_MODE
    ):
        os.chmod(path, DIR_MODE)


def is_link(path: Path) -> bool:
    if WINDOWS:
        from listener import is_link as linked

        return linked(path)
    return path.is_symlink()


def private_dir_info(path: Path, info: os.stat_result) -> bool:
    if WINDOWS:
        from listener import private_dir

        return private_dir(path, info)
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def replace_file(src: Path, dst: Path) -> None:
    if WINDOWS:
        from listener import replace

        replace(src, dst)
    else:
        os.replace(src, dst)


def remove_file(path: Path) -> None:
    if WINDOWS:
        from listener import remove

        remove(path)
    else:
        os.unlink(path)


def write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | NOFOLLOW | BINARY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp, path)
    except BaseException:
        with contextlib.suppress(*GONE_OR_HELD):
            os.unlink(tmp)
        raise
    fsync_dir(path.parent)


def _encode(record: object) -> bytes:
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def append_line(path: Path, record: dict) -> None:
    created = not os.path.lexists(path)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | NOFOLLOW | BINARY, 0o600)
    try:
        remaining = _encode(record)
        while remaining:
            written = os.write(fd, remaining)
            remaining = remaining[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    if created:
        fsync_dir(path.parent)


def _read_all(fd: int, limit: int) -> bytes | None:
    data = bytearray()
    while True:
        chunk = os.read(fd, 8192)
        if not chunk:
            return bytes(data)
        data.extend(chunk)
        if len(data) > limit:
            return None


def read_json_bounded(path: Path, limit: int) -> object:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise Refused("not_regular")
    fd = os.open(path, os.O_RDONLY | NOFOLLOW | BINARY)
    try:
        data = _read_all(fd, limit)
    finally:
        os.close(fd)
    if data is None:
        raise Refused("too_large")
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Refused("bad_json") from None


def now_iso(now: float | None = None) -> str:
    value = time.time() if now is None else now
    struct = time.gmtime(value)
    millis = int((value - int(value)) * 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", struct) + f".{millis:03d}Z"


# ---------------------------------------------------------------- process helpers


def _ps(args: list[str]) -> str | None:
    try:
        proc = subprocess.run(  # noqa: S603
            ["/bin/ps", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def pid_alive(pid: int) -> bool:
    if WINDOWS:
        from listener import pid_alive as alive

        return alive(pid)
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def process_start(pid: int) -> str | None:
    if WINDOWS:
        from listener import process_start as started

        value = started(pid)
        return None if value is None else str(value)
    return _ps(["-o", "lstart=", "-p", str(pid)])


def _ps_fields(pid: int) -> tuple[int, str] | None:
    if WINDOWS:
        from listener import process_table

        return process_table().get(pid)
    out = _ps(["-o", "ppid=,comm=", "-p", str(pid)])
    if not out:
        return None
    parts = out.split(None, 1)
    if len(parts) != PS_PAIR or not parts[0].isdigit():
        return None
    return int(parts[0]), os.path.basename(parts[1].strip()).lstrip("-")


def _windows_host_pid() -> int:
    """Walk up from the parent past launcher and shell hops; stop where a pid looks reused."""
    from listener import process_start as started
    from listener import process_table

    table = process_table()
    pid = os.getppid()
    for _ in range(WINDOWS_MAX_HOPS):
        entry = table.get(pid)
        if entry is None:
            break
        ppid, name = entry
        if name not in WINDOWS_HOPS and not name.startswith("python"):
            break
        parent_start, child_start = started(ppid), started(pid)
        if ppid not in table or (
            parent_start is not None and child_start is not None and parent_start > child_start
        ):
            break
        pid = ppid
    return pid


def orphaned() -> bool:
    """The host that started this process is gone (POSIX: re-parented to init)."""
    parent = os.getppid()
    if not WINDOWS:
        return parent == 1
    start = _PARENT["start"]
    return not pid_alive(parent) or (start is not None and process_start(parent) != start)


def host_pid() -> int:
    """Walk up from the parent past at most three shell hops; the host is the first non-shell."""
    if WINDOWS:
        return _windows_host_pid()
    pid = os.getppid()
    for _ in range(3):
        fields = _ps_fields(pid)
        if fields is None:
            break
        ppid, comm = fields
        if comm not in SHELLS or ppid <= 1:
            break
        pid = ppid
    return pid


def host_info(cwd: object) -> dict:
    pid = host_pid()
    return {
        "pid": pid,
        "start": process_start(pid),
        "cwd": cwd if isinstance(cwd, str) and os.path.isabs(cwd) else None,
    }


def lease_live(lease: object, now: float) -> bool:
    if not isinstance(lease, dict):
        return False
    pid = lease.get("pid")
    if not isinstance(pid, int) or not pid_alive(pid):
        return False
    heartbeat = lease.get("heartbeat_at")
    if not isinstance(heartbeat, (int, float)) or now - heartbeat > LEASE_STALE_SECONDS:
        return False
    start = lease.get("start")
    current = process_start(pid)
    return not (start is not None and current is not None and start != current)


# ---------------------------------------------------------------- state model


def default_state() -> dict:
    return {
        "v": 1,
        "live": None,
        "state": "idle",
        "surface": "hook",
        "rearm": "stop",
        "probe": False,
        "generation": 0,
        "arm_id": None,
        "wake_epoch": None,
        "armed_at": None,
        "host_pid": None,
        "host_start": None,
        "cwd": None,
        "lease": None,
        "channel": None,
        "pending": [],
        "seen": [],
        "counters": dict.fromkeys(COUNTER_KEYS, 0),
        "wakes": {"arm": 0, "window": []},
        "last_dispatch_at": None,
        "dispatched_unobserved": [],
        "last_event": None,
        "probe_ran_at": None,
        "stop_reason": None,
        "max_wakes": None,
        "last_outcome": None,
        "observed_command_name": None,
        "journal_bytes": 0,
        "updated_at": None,
    }


def _ids(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and EVENT_ID_RE.fullmatch(item)]


def merge_state(st: dict, raw: dict) -> None:
    for key in st:
        if key in raw:
            st[key] = raw[key]
    counters = dict.fromkeys(COUNTER_KEYS, 0)
    raw_counters = st["counters"] if isinstance(st["counters"], dict) else {}
    for key in COUNTER_KEYS:
        value = raw_counters.get(key, 0)
        counters[key] = value if isinstance(value, int) else 0
    st["counters"] = counters
    wakes = st["wakes"] if isinstance(st["wakes"], dict) else {}
    window = wakes.get("window")
    arm = wakes.get("arm")
    st["wakes"] = {
        "arm": arm if isinstance(arm, int) else 0,
        "window": _numbers(window),
    }
    st["pending"] = _ids(st["pending"])
    st["seen"] = _ids(st["seen"])[-SEEN_WINDOW:]
    st["dispatched_unobserved"] = _ids(st["dispatched_unobserved"])[-DISPATCH_HISTORY:]
    if not isinstance(st["journal_bytes"], int):
        st["journal_bytes"] = 0


def _numbers(value: object) -> list[float]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, (int, float))]


def remember_seen(st: dict, event_id: str) -> None:
    st["seen"].append(event_id)
    del st["seen"][:-SEEN_WINDOW]


def set_last_event(st: dict, event_id: str, stage: str, outcome: str, **times: str | None) -> None:
    previous = st.get("last_event") if isinstance(st.get("last_event"), dict) else {}
    last = {
        "id": event_id,
        "stage": stage,
        "outcome": outcome,
        "received_at": previous.get("received_at") if previous.get("id") == event_id else None,
        "dispatch_attempted_at": None,
        "turn_observed_at": None,
    }
    if previous.get("id") == event_id:
        last.update({k: previous.get(k) for k in ("dispatch_attempted_at", "turn_observed_at")})
    last.update(times)
    st["last_event"] = last


@contextlib.contextmanager
def bounded_lock(path: Path, shared: bool = False) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | NOFOLLOW | BINARY, 0o600)
    try:
        deadline = time.monotonic() + 2.0
        while True:
            try:
                if WINDOWS:
                    from listener import lock_file

                    lock_file(fd, shared=shared)
                else:
                    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                    fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Busy() from None
                time.sleep(0.02)
        try:
            yield
        finally:
            if WINDOWS:
                from listener import unlock_file

                unlock_file(fd)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class SessionStore:
    """Per-session files under wake/sessions/<sid>/. Callers hold lock() for read-modify-write."""

    def __init__(self, wake: Path, sid: str, control_wake: Path | None = None) -> None:
        self.wake = wake
        self.control_wake = control_wake if control_wake is not None else wake
        self.sid = sid
        self.root = wake / "sessions" / sid
        self.state_path = self.root / "state.json"
        self.journal_path = self.root / "journal.jsonl"
        self.lock_path = self.root / "lock"
        self.spool = self.root / "spool"
        self.hosts = wake / "hosts"

    def lock(self) -> contextlib.AbstractContextManager[None]:
        return bounded_lock(self.lock_path)

    def journal_size(self) -> int:
        try:
            return os.lstat(self.journal_path).st_size
        except FileNotFoundError:
            return 0

    def journal(
        self,
        kind: str,
        event_id: str,
        surface: str | None = None,
        gen: int | None = None,
        why: str | None = None,
    ) -> None:
        record: dict = {"v": 1, "t": kind, "id": event_id, "at": now_iso()}
        if surface is not None:
            record["surface"] = surface
        if gen is not None:
            record["gen"] = gen
        if why is not None:
            record["why"] = why
        append_line(self.journal_path, record)

    def _compact_journal(self) -> None:
        try:
            data = self.journal_path.read_bytes()
        except FileNotFoundError:
            return
        lines = data.splitlines(keepends=True)
        if len(lines) <= JOURNAL_MAX_LINES:
            return
        write_private(self.journal_path, b"".join(lines[-JOURNAL_KEEP:]))

    def load(self, *, repair: bool = True) -> dict:
        raw = read_json_bounded(self.state_path, STATE_MAX_BYTES)
        st = default_state()
        if isinstance(raw, dict):
            merge_state(st, raw)
        size = self.journal_size()
        if repair and size != st["journal_bytes"]:
            if size > st["journal_bytes"]:
                reconcile_journal(st, self.journal_path, st["journal_bytes"])
            self.save(st)
        return st

    def save(self, st: dict) -> None:
        self._compact_journal()
        st["journal_bytes"] = self.journal_size()
        st["updated_at"] = now_iso()
        ensure_private_dir(self.root, chmod=False)
        write_private(self.state_path, _encode(st))


def reconcile_journal(st: dict, journal_path: Path, start: int) -> None:
    """Re-add recv lines a crash left unsaved (journal appended, state not persisted)."""
    try:
        data = journal_path.read_bytes()
    except FileNotFoundError:
        return
    for line in data[start:].splitlines():
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("t") != "recv":
            continue
        event_id = record.get("id")
        if not isinstance(event_id, str) or not EVENT_ID_RE.fullmatch(event_id):
            continue
        if event_id in st["seen"] or event_id in st["pending"]:
            continue
        st["pending"].append(event_id)
        remember_seen(st, event_id)
        st["counters"]["received"] += 1


# ---------------------------------------------------------------- event sources


ACQUIRE_HANDOFF_ATTEMPTS = 5
HOSTED_HANDOFF_SECONDS = 32
HOSTED_HANDOFF_ATTEMPTS = 9
HOSTED_HANDOFF_INTERVAL = 4
HOSTED_ACQUIRE_SECONDS = 21
HOSTED_DELIVERY_SECONDS = 12
HOSTED_RENEW_SECONDS = 8
HOSTED_RENEW_MARGIN = HOSTED_DELIVERY_SECONDS + 5
LOCAL_REQUEST_SECONDS = 0.5
JOIN_SECONDS = 8.0
CHANNEL_OPEN_SECONDS = 18
PAGE_LIMIT = 8
SLEEP_JUMP_SECONDS = 30
MAX_GENERATION_RESETS = 3
_WAIT_HINT_STATUSES = (429, 503)
_TOO_MANY = 429
_SERVER_ERROR = 500
FALLBACKS_TO_REST = 2  # signal calls saved by the plain call before the signal call rests
MAX_WAIT_HINT_SECONDS = 300  # a longer Retry-After is cut to 0.4.1's longest step
LEASE_SPACING_SECONDS = 5  # between two lease calls after a failed renewal
END_SECONDS = 2  # with less lease than this, no replay fits after a failed renewal
RELEASE_SECONDS = 3  # the hosted limit of the release made before a new acquire
UNREACHED_WAIT_SECONDS = 2  # past the lease end, after a release that did not arrive
LONG_LEASE_SECONDS = 31  # a plain lease is at most 30 s, so a longer one carries a signal
POLL_REPLAY_SECONDS = 3  # 0.4.1's replay timer, used while no channel is open
FAILING_REPLAY_SECONDS = 1  # while a renewal is failing; never more than one replay a second
SAFETY_SECONDS = 60  # with alerts on, look for new messages about once a minute
SAFETY_JITTER_SECONDS = 5
# A silent drop is found in about 15 s: a heartbeat every 10 s, and 5 s for its reply.
HEARTBEAT_TIMES = {"heartbeat_seconds": 10.0, "heartbeat_reply_seconds": 5.0}
STATUS_FIELDS = ("observed_command_name", "updated_at")


def lock_dispatch(store, locks):
    locks.enter_context(bounded_lock(store.control_wake / "dispatch.lock", shared=True))
    locks.enter_context(store.lock())


def enrollment_identity(key):
    return tuple(
        (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_mtime_ns, info.st_ctime_ns)
        for info in (key.lstat(), key.with_name("enrollment.json").lstat())
    )


class HostedRequestGuard:
    """Yield the locks during I/O and admit results only for the same waiter and enrollment."""

    def __init__(self, store, locks, gen, host, deadline):
        self.store = store
        self.locks = locks
        self.gen = gen
        self.host = host
        self.deadline = deadline

    def _check(self, st, endpoint, key, identity):
        from listener import Refused as APIRefused
        from listener import listener_endpoint

        waiter = st["lease"]
        try:
            if (
                st["state"] != "armed"
                or st["generation"] != self.gen
                or not isinstance(waiter, dict)
                or waiter.get("gen") != self.gen
                or waiter.get("pid") != os.getpid()
                or orphaned()
                or not pid_alive(self.host)
                or not dispatch_allowed(self.store, st)
                or not active_scope(self.store, st)
                or listener_endpoint() != endpoint
                or enrollment_identity(key) != identity
            ):
                raise StaleWaiter
        except (APIRefused, Refused, OSError):
            raise StaleWaiter from None
        if time.monotonic() >= self.deadline:
            raise ExpiredWaiter

    @contextlib.contextmanager
    def unlocked(self, st, endpoint, key, identity, seconds, cutoff):
        from listener import ListenerFailure

        before = self.store.load(repair=False)
        journal_size = self.store.journal_size()
        self._check(before, endpoint, key, identity)
        host_start = process_start(self.host)
        self.locks.close()
        now = time.monotonic()
        end = min(now + seconds, cutoff, self.deadline)
        try:
            if end <= now:
                raise ListenerFailure("connection_failed")
            yield end - now
        finally:
            try:
                lock_dispatch(self.store, self.locks)
                after = self.store.load(repair=False)
                metadata = {field: after.pop(field) for field in STATUS_FIELDS}
                for field in STATUS_FIELDS:
                    before.pop(field)
                if (
                    before != after
                    or journal_size != self.store.journal_size()
                    or (host_start is not None and host_start != process_start(self.host))
                ):
                    raise StaleWaiter
                self._check(after, endpoint, key, identity)
            except (Busy, OSError, Refused):
                raise StaleWaiter from None
            st.update(metadata)
            if time.monotonic() >= end:
                raise ListenerFailure("connection_failed")
            st["lease"]["heartbeat_at"] = time.time()


def _clock() -> float:
    """The push clock. It reads this module's `time` at call time, so a fake clock reaches it."""
    return time.monotonic()


def _start_digest(pid: int) -> str:
    """The owner's start mark: 32 hex characters of SHA-256 of the `ps` start text (C18.12)."""
    text = process_start(pid) or ""
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _owner_running(owner: object) -> bool:
    """True when the saved owner "<pid>:<digest>" names a process that is still running."""
    if not isinstance(owner, str):
        return False
    pid_text, _, digest = owner.partition(":")
    if not pid_text.isdigit():
        return False
    pid = int(pid_text)
    return pid_alive(pid) and _start_digest(pid) == digest


def _release_reached(error: BaseException) -> bool:
    """True when a release reached the server (C20.5): any answer but a lost connection, 429 or
    5xx. A 200 with a body that is not JSON counts as reached.
    """
    from listener import Refused as APIRefused
    from reconnect import RETRY, classify

    if isinstance(error, APIRefused):
        return classify(error) != RETRY
    return isinstance(error, (ValueError, RecursionError))


def _asks_for_a_wait(error: BaseException) -> bool:
    """A 429, or a 503 with `Retry-After`: the server asked the client to wait (R-4)."""
    return getattr(error, "status", None) == _TOO_MANY or _retry_hint(error) is not None


def _unanswered(error: BaseException) -> bool:
    """A call that got no answer: a lost connection or a time limit."""
    return getattr(error, "reason", None) == "connection_failed"


def _server_fault(error: BaseException) -> bool:
    """A 5xx answer from the server."""
    status = getattr(error, "status", None)
    return status is not None and _SERVER_ERROR <= status < _SERVER_ERROR + 100


def _retry_hint(error: BaseException) -> int | None:
    """The `Retry-After` seconds of a 429 or 503 refusal, or None."""
    if getattr(error, "status", None) in _WAIT_HINT_STATUSES:
        value = getattr(error, "retry_after", None)
        if isinstance(value, int) and value >= 0:
            return value
    return None


class LiveDelivery:
    """Lease held by the process that emits the notification (plan 2.3; B8-1 to B8-22).

    The lease is kept across retries: `push` (a doorbell `PushLink`) decides when to renew, open
    the channel or replay. Every network call runs without the store and dispatch locks, except
    `channel.step(0.0)` (C23.7). Planned channel closes are retired here and closed by `flush`,
    which `_wait_loop` calls outside the locks.
    """

    def __init__(self) -> None:
        self.client = None
        self.endpoint = None
        self.credential = None
        self.params = {}
        self.next_poll = 0.0
        self.arm = None
        self.reference = None
        self.acquire_until = 0.0
        self.acquire_after = 0.0
        self.acquire_attempts = 0
        self.adopt_check_at = 0.0
        self.conflict_retry_after = None
        self.guard = None
        self.key = None
        self.identity = None
        self.clock = None
        self.reconnector = None
        self.reconnect_attempts = 0
        self.push = None
        self.channel = None
        self.retired = []
        self.fence_path = None
        self.sink = None
        self.owner = None
        self.confirm_pending = False
        self.renew_soon = False
        self.lease_replayed = False
        self.generation_resets = 0
        self.attempt_first = True
        self.attempt_acquired = None
        self.anchor = None
        self.wait_hint = None
        self.wait_error_at = None
        self.owner_seen = False
        self.deadline = 0.0  # the lease deadline; `_sync` copies it from the push state
        self.gen = 0
        self.waiter_end = float("inf")
        self.jitter = random.Random()  # noqa: S311 - jitter, not security
        self.safety_at = None
        self.keep_status = False  # a Reconnecting state set inside an attempt stays to the wake
        self._reset_renewal()

    def _reset_renewal(self) -> None:
        """Forget everything this waiter learned about renewals (a new arm, or a close)."""
        self.plain_only = False  # a signal call failed, and the plain call has not worked since
        self.signal_failed = False
        self.fallbacks = 0
        self.long_lease = False
        self.shortened = False  # B8-27 shortened the lease in the last renewal turn
        self.last_lease_call = None
        self.hold_until = 0.0  # no lease call before this time (a server-asked wait)
        self.full_page = False
        self.replayed_at = None
        self.retry_index = 0
        self.renewal_failing = False  # from a failed renewal to the next good one
        self._settle_renewal()

    def _settle_renewal(self) -> None:
        """No renewal failure is pending."""
        self.gave_up = False  # a plain lease whose renewal got no answer: it gets no other
        self.retry_error = None
        self.retry_at = None
        self.release_wanted = False

    def close(self) -> None:
        """Planned close, then release, then forget the fence (B8-20, C18.12, C20.5)."""
        import doorbell

        self._retire()
        self.flush()
        if self.client is not None and "fence" in self.params:
            try:
                self.client.request("ReleaseListener", self.params, timeout=LOCAL_REQUEST_SECONDS)
                reached = True
            except Exception as error:
                reached = _release_reached(error)
            if reached and self._names_me():
                doorbell.forget_fence(self.fence_path)
        self.client = None
        self.endpoint = None
        self.credential = None
        self.params = {}
        self.arm = None
        self.reference = None
        self.next_poll = 0.0
        self.acquire_until = 0.0
        self.acquire_after = 0.0
        self.acquire_attempts = 0
        self.adopt_check_at = 0.0
        self.conflict_retry_after = None
        self.key = None
        self.identity = None
        self.push = None
        self.fence_path = None
        self.sink = None
        self.owner = None
        self.confirm_pending = False
        self.renew_soon = False
        self.lease_replayed = False
        self.attempt_first = True
        self.attempt_acquired = None
        self.anchor = None
        self.wait_hint = None
        self.owner_seen = False
        self.deadline = 0.0
        self.safety_at = None
        self.keep_status = False
        self._reset_renewal()

    def notice(self, event_id: str, last_wake: int | None = None) -> bytes:
        from listener import UUID

        marker = f"{MARKER_EVENT} {event_id}"
        tenant = self.params.get("tenant")
        if self.reference and isinstance(tenant, str) and re.fullmatch(f"{UUID}/{UUID}", tenant):
            workspace = tenant.partition("/")[0]
            text = (
                f"{marker} workspace={workspace} reference={self.reference}\n"
                f"{REFERENCED_WAKE_GUIDANCE}\n"
            )
        else:
            text = f"{marker}\n"
        if last_wake is not None:
            text += f"COHORTED_LAST_WAKE max_wakes={last_wake}\n"
        return text.encode()

    def confirm(self) -> None:
        """Record a successful acquire or renew for the reconnect policy (local clock only)."""
        if self.reconnector is not None:
            self.reconnector.lease_confirmed()

    def prepare_reconnect(self) -> None:
        """Reset the attempt state for the next step. It never drops the fence on the local
        deadline (C18.6); only a server refusal drops it (`drop_refused`).
        """
        self.reference = None
        self.next_poll = 0.0
        self.acquire_until = 0.0
        self.acquire_after = 0.0
        self.acquire_attempts = 0
        self.adopt_check_at = 0.0
        self.lease_replayed = False  # the first replay of the attempt comes first
        self.renew_soon = False  # the renewal stays due: _renew_at lives through the attempt
        self.keep_status = False
        if not (self.gave_up and self.push is not None and self._lease_left() >= END_SECONDS):
            self._settle_renewal()

    def _lease_left(self) -> float:
        return self.push.deadline - time.monotonic()

    def retire_for_wait(self) -> None:
        """Before every reconnect wait: a planned close, closed outside the locks."""
        self._retire()
        self.flush()

    def drop_refused(self) -> None:
        """A server refusal ended the lease (B8-16): planned close, drop, forget (owner check)."""
        self._retire()
        self.long_lease = False
        self.full_page = False
        self._settle_renewal()
        self.params.pop("fence", None)
        if self.push is not None:
            self.push.drop()
            self._sync()
        if self._names_me():
            import doorbell

            doorbell.forget_fence(self.fence_path)

    def flush(self) -> None:
        """Close the channels retired by a planned close. Called outside the locks (C23.7)."""
        while self.retired:
            channel = self.retired.pop()
            with contextlib.suppress(Exception):
                channel.close()

    def _retire(self) -> None:
        """A planned close (B8-8): the channel is closed later, with no backoff."""
        channel, self.channel = self.channel, None
        if channel is not None:
            self.retired.append(channel)
        if self.push is not None:
            self.push.channel_closed_cleanly()

    def _retire_failed(self) -> None:
        """A failed channel (B8-7): closed like a planned close, but with the socket backoff. The
        backoff is noted first: the planned close forgets whether the channel was a socket.
        """
        self.push.socket_failed()
        self._retire()

    def _owner_text(self) -> str:
        if self.owner is None:
            pid = os.getpid()
            self.owner = f"{pid}:{_start_digest(pid)}"
        return self.owner

    def _names_me(self) -> bool:
        import doorbell

        if self.fence_path is None:
            return False
        record = doorbell.load_fence_record(self.fence_path)
        return record is not None and record[1] == self._owner_text()

    def _sync(self) -> None:
        """Keep `params` and the deadline equal to the push state."""
        if self.push.fence is None:
            self.params.pop("fence", None)
        else:
            self.params["fence"] = self.push.fence
        self.deadline = self.push.deadline

    def _attach(self, store) -> None:
        """Per arm: the push state, the saved fence and the diagnostic log in the session folder."""
        import doorbell

        self.push = doorbell.PushLink(clock=_clock)
        self.fence_path = store.root / "fence.json"
        # shortcut: no doorbell.log on Windows; doorbell.py stays byte-identical (user froze other
        # packages). Add a Windows branch to doorbell._append_diagnostic when all copies may change.
        self.sink = (
            (lambda _line: None)
            if WINDOWS
            else doorbell.diagnostic_sink(store.root / "doorbell.log")
        )
        self.owner = None
        self.anchor = None

    def _clock_check(self) -> None:
        """Mac sleep (B8-22): a wall step the monotonic clock did not see retires the channel and
        makes the next renewal due at once.
        """
        wall, mono = time.time(), time.monotonic()
        if self.anchor is not None and (
            (wall - self.anchor[0]) - (mono - self.anchor[1]) > SLEEP_JUMP_SECONDS
        ):
            self._retire()
            if self.push.fence is not None:
                self.push.expire()
            self._sync()
        self.anchor = (wall, mono)

    def _expired(self, st, text: str):
        """A local lease deadline passed (C18.10, item 11). The fence stays. After ready this is
        the RETRY text; before ready it is today's stop text.
        """
        from listener import Refused as APIRefused

        self._retire()
        self.push.expire()
        self._sync()
        if st["live"].get("ready_once"):
            raise APIRefused("Listener lease expired.")
        raise Refused(text)

    @contextlib.contextmanager
    def _request(self, st, seconds, cutoff):
        """The window of one network call. It yields the call's time limit: what the guard has
        left on a hosted run, the loopback limit otherwise.
        """
        if self.guard is None:
            yield LOCAL_REQUEST_SECONDS
            return
        with self.guard.unlocked(
            st, self.endpoint, self.key, self.identity, seconds, cutoff
        ) as budget:
            self.client.budget = budget
            try:
                yield budget
            finally:
                self.client.budget = LOCAL_REQUEST_SECONDS

    def _note_deadline(self, store, st) -> None:
        """Keep the record that status reads as new as the lease (C24.5). Before the first ready
        replay of a listen nothing is written, so status does not say ready early.
        """
        waiter = st["lease"]
        if (
            isinstance(waiter, dict)
            and waiter.get("gen") == self.gen
            and (st["live"].get("ready_once") or "remote_deadline" in waiter)
        ):
            waiter["remote_deadline"] = self.deadline
            store.save(st)

    def _margin(self) -> int:
        """0.4.1's renewal margin."""
        return HOSTED_RENEW_MARGIN if self.guard else 4

    def _renewal_cutoff(self) -> float:
        """The time a renewal's limit is cut at. While the lease is live it is the lease end, so
        each call gets the number 0.4.1 gave it (C26.7). A fence whose lease has ended, or was
        adopted, is cut at the waiter's own end, so its renewal can still be sent (C23.5).
        """
        if self.guard is None:
            return self.deadline
        if self.push.lease_live():
            return min(self.guard.deadline, self.push.deadline)
        return self.guard.deadline

    def _call_limits(self) -> tuple[float, float]:
        """The longest limit of the next replay or fetch, and the limit of one renewal."""
        if self.guard is None:
            return LOCAL_REQUEST_SECONDS, LOCAL_REQUEST_SECONDS
        return HOSTED_DELIVERY_SECONDS, HOSTED_RENEW_SECONDS

    def _check_saved(self) -> bool:
        """Re-read `fence.json` (C19.5, C20.7). A saved fence whose owner is not running is
        adopted as stale (deadline 0) after a re-save that names this waiter. A missing file means
        the lease is free: the next acquire goes at once.
        """
        import doorbell

        record = doorbell.load_fence_record(self.fence_path)
        if record is None:
            # The owner that held the file has removed it: acquire at once.
            if self.owner_seen:
                self.acquire_after = 0.0
                self.owner_seen = False
            return False
        fence, owner = record
        if _owner_running(owner):
            self.owner_seen = True
            return False
        from listener import INPUT_WAKE_VERSION, Refused as APIRefused

        try:
            doorbell.save_fence(self.fence_path, fence, owner=self._owner_text())
        except (OSError, APIRefused):
            return False
        self.push.took(doorbell.Lease(fence, 0.0, INPUT_WAKE_VERSION))
        self._sync()
        self.lease_replayed = False
        self.next_poll = 0.0
        self.acquire_after = 0.0  # the held fence is tried at once
        return True

    def _conflict_wait_allowed(self, st) -> bool:
        """B8-5 (C20.1, C23.6): one long wait, only after ready, with a `Retry-After` seen in the
        handoff, and only when no running owner is named in `fence.json`.
        """
        import doorbell

        if self.conflict_retry_after is None or self.push.conflict_waited:
            return False
        if not st["live"].get("ready_once"):
            return False
        record = doorbell.load_fence_record(self.fence_path)
        return not (
            record is not None and record[1] != self._owner_text() and _owner_running(record[1])
        )

    def _start_conflict_wait(self, store, st, now: float) -> None:
        """B8-5, done without blocking (C20.7): the handoff restarts after `Retry-After`."""
        self.push.conflict_waited = True
        self.acquire_after = now + self.conflict_retry_after
        self.acquire_until = self.acquire_after + HOSTED_HANDOFF_SECONDS
        self.acquire_attempts = 0
        self.reconnect_attempts += 1
        self.keep_status = True  # inside the attempt: Reconnecting stays to a paced wake
        st["live"]["reconnecting"] = {"attempt": self.reconnect_attempts}
        store.save(st)

    def _acquire(self, store, st) -> bool:
        """Acquire first, with no takeover: when no fence is held, and when the held or adopted
        fence is past its local end (plan 2.1). A 409 goes to the handoff (B8-5, C20.7); while a
        fence is held it is renewed once. True when this waiter holds a lease now.
        """
        import doorbell
        from listener import LeaseConflict, ListenerFailure

        now = time.monotonic()
        if now < self.hold_until:
            return False  # a wait the server asked for, or a release that did not arrive
        if self.push.fence is None and now >= self.adopt_check_at:
            self.adopt_check_at = now + HOSTED_HANDOFF_INTERVAL
            self._check_saved()
        if not self.acquire_until:
            self.acquire_until = now + (HOSTED_HANDOFF_SECONDS if self.guard else 5)
        attempts = HOSTED_HANDOFF_ATTEMPTS if self.guard else ACQUIRE_HANDOFF_ATTEMPTS
        if now >= self.acquire_until or self.acquire_attempts >= attempts:
            if not self._conflict_wait_allowed(st):
                raise LeaseConflict("Listener lease handoff timed out.")
            self._start_conflict_wait(store, st, now)
            return False
        if now < self.acquire_after:
            return False
        self.acquire_attempts += 1
        self.last_lease_call = now
        asked = now
        held = []
        try:
            with self._request(st, HOSTED_ACQUIRE_SECONDS, self.acquire_until) as seconds:
                held.append(
                    doorbell.acquire(
                        self.endpoint,
                        self.credential,
                        self.params["tenant"],
                        seconds=min(seconds, HOSTED_ACQUIRE_SECONDS),
                    )
                )
        except doorbell.LeaseConflict as error:
            # The previous Stop hook releases its lease as it exits. Retry-After is kept for B8-5
            # and not waited for here.
            self.conflict_retry_after = error.retry_after
            self.acquire_after = (
                time.monotonic() + HOSTED_HANDOFF_INTERVAL if self.guard else now + 1
            )
            if self.push.fence is None:
                return False
            return self._renew_held(store, st, asked, error.retry_after)
        except ListenerFailure as error:
            if self.guard is not None and error.reason == "connection_failed":
                raise HostedAcquireConnectionFailed from None
            raise
        finally:
            # A lease that the server granted is taken even when the guard then ends the call,
            # so the release at stop covers it.
            if held:
                self._took_lease(store, st, held[0])
        return True

    def _took_lease(self, store, st, found) -> None:
        """Record an acquired lease: push state, saved fence (owner named), confirmation. No
        renewal follows at once: the first one comes at the 0.4.1 time (C24.1).
        """
        import doorbell
        from listener import Refused as APIRefused

        self._retire()  # a channel of an earlier lease
        self.push.took(found)
        if _clock() < found.deadline - self._margin():
            self.push.renewed(found)
        self.acquire_until = 0.0
        self.acquire_after = 0.0
        self.acquire_attempts = 0
        self.conflict_retry_after = None
        self.lease_replayed = False
        self.renew_soon = False
        self.next_poll = 0.0
        self.long_lease = False
        self.full_page = False
        self.safety_at = None
        self.retry_index = 0
        self._settle_renewal()
        with contextlib.suppress(OSError, APIRefused):  # listening goes on without a saved fence
            doorbell.save_fence(self.fence_path, found.fence, owner=self._owner_text())
        self._sync()
        self.confirm()
        self._note_deadline(store, st)

    def _renew_held(self, store, st, asked: float, retry_after: int | None) -> bool:
        """After a 409 while a fence is held: the lease may still be ours (a lost reply, or a
        second the server's lease outlives ours). Renew it once. A refusal means the lease is
        another listener's: forget it, and the 409 stays with the handoff.

        When that renewal fails but the 409 says the server's lease has more than a plain one
        left, messages are read with the held fence until it would end (C26.3). A 401 there
        shows that the lease is another's.
        """
        from listener import ListenerFailure
        from listener import Refused as APIRefused
        from reconnect import RETRY, classify

        try:
            self._renew(st)
        except APIRefused as error:
            if isinstance(error, ListenerFailure) and error.reason == "lease_lost":
                self.drop_refused()
                return False
            self.renewal_failing = True
            if (
                classify(error) == RETRY
                and st["live"].get("ready_once")
                and retry_after is not None
                and retry_after > LONG_LEASE_SECONDS - 1
            ):
                waited = self._mark_failure(error)
                self.retry_error, self.retry_at = error, None
                self.release_wanted = waited is None and _server_fault(error)
                # The server's lease ends no earlier than this.
                self.push.deadline = asked + retry_after - 1
                self.push.signal = None
                self.long_lease = False
                self.lease_replayed = False
                self.next_poll = 0.0
                self.acquire_until = 0.0
                self.acquire_after = 0.0
                self.acquire_attempts = 0
                self._sync()
                self._note_deadline(store, st)
                return True
            self._mark_failure(error)
            self._note_deadline(store, st)
            raise  # the fence is kept for the next attempt
        self.acquire_until = 0.0
        self.acquire_after = 0.0
        self.acquire_attempts = 0
        self.conflict_retry_after = None
        self.lease_replayed = False
        self.next_poll = 0.0
        self._renewal_done(store, st)
        return True

    def _plain_renewal(self, st, cutoff, confirm: bool):
        """One `CohortedRenewListener`, or the confirm of a refused signal call. When a lease with
        a signal gets no good answer, the server may now hold a plain 30 s lease (B8-27).
        """
        import doorbell
        from listener import Refused as APIRefused
        from reconnect import RETRY, classify

        endpoint, credential = self.endpoint, self.credential
        tenant, fence = self.params["tenant"], self.push.fence
        started = time.monotonic()
        self.last_lease_call = started
        hints = []
        try:
            with self._request(st, HOSTED_RENEW_SECONDS, cutoff) as budget:
                seconds = min(budget, HOSTED_RENEW_SECONDS)
                if not confirm:
                    return doorbell.renew_listener(
                        endpoint, credential, tenant, fence=fence, seconds=seconds
                    )
                found = doorbell.confirm_signal_refusal(
                    endpoint,
                    credential,
                    tenant,
                    fence=fence,
                    # It never waits (so never past the lease, B8-30): the wait is the loop's.
                    wait=lambda hint: bool(hints.append(hint)),
                    seconds=seconds,
                )
            if found is None:
                # A 429 or 503 decides nothing. It is a retry, with the wait the server asked for.
                error = APIRefused("Cohorted.ai request failed (HTTP 429).")
                error.status = 429
                error.retry_after = hints[-1]
                raise error
            return found
        except APIRefused as error:
            if self.long_lease and classify(error) == RETRY:
                self._shorten(started)
            raise

    def _shorten(self, started: float) -> None:
        """B8-27: poll with the held fence on a lease that ends as a plain one would."""
        self.push.deadline = min(self.push.deadline, started + 29)
        self.push.signal = None
        self.long_lease = False
        self.shortened = True
        self.next_poll = 0.0
        self._retire()
        self._sync()

    def _signal_renewal(self, st, cutoff):
        """One `CohortedRenewSignal` (C24.2). It returns the renewal, or None when the plain call
        must follow in this turn.
        """
        import doorbell
        from listener import ListenerFailure
        from listener import Refused as APIRefused

        self.last_lease_call = time.monotonic()
        try:
            with self._request(st, HOSTED_RENEW_SECONDS, cutoff) as seconds:
                result = doorbell.renew_signal(
                    self.endpoint,
                    self.credential,
                    self.params["tenant"],
                    fence=self.push.fence,
                    cursor=st["live"]["cursor"],
                    report=self.sink,
                    seconds=min(seconds, HOSTED_RENEW_SECONDS),
                )
        except doorbell.SignalUnsupported:
            self.push.probe.unsupported()
            return None
        except doorbell.SignalCallRefused:
            return self._confirm(st, cutoff)
        except APIRefused as error:
            if _asks_for_a_wait(error):
                raise  # no second call in this turn (R-4)
            self.signal_failed = True
            if isinstance(error, ListenerFailure) and error.reason == "connection_failed":
                self.plain_only = True  # the next try is the plain call
                raise
            return None
        self.signal_failed = False
        self.fallbacks = 0
        return result

    def _renew(self, st) -> None:
        """One renewal turn with the held fence (C24.2, C24.3, R-4, H19). Each call's time limit is
        cut at `_renewal_cutoff`. Only the answer of the plain call can stop listening.
        """
        import doorbell
        from listener import Refused as APIRefused
        from reconnect import RETRY, classify

        push = self.push
        self.shortened = False
        cutoff = self._renewal_cutoff()
        started = time.monotonic()
        result = None
        if self.confirm_pending:
            result = self._confirm(st, cutoff)
        elif not self.plain_only and push.probe.may_try():
            result = self._signal_renewal(st, cutoff)
        if result is None:
            started = time.monotonic()
            try:
                result = self._plain_renewal(st, cutoff, False)
            except APIRefused as error:
                if self.signal_failed and classify(error) == RETRY:
                    self.plain_only = True
                raise
            self.plain_only = False
            if self.signal_failed:
                self.signal_failed = False
                self.fallbacks += 1
                if self.fallbacks >= FALLBACKS_TO_REST:
                    self.fallbacks = 0
                    push.probe.unsupported()  # an hour without the signal call
        flag_off = isinstance(result, doorbell.Renewal) and result.signal is None
        if flag_off and not result.signal_invalid:
            # Flag off (H19): the plain lease keeps the 0.4.1 renewal timing.
            push.renewed(doorbell.Lease(*result[:3]))
            if result.behind:
                push.request_replay("behind")
        else:
            push.renewed(result)
        self.long_lease = push.deadline - started > LONG_LEASE_SECONDS
        self.renew_soon = False
        self._sync()
        self.confirm()

    def _confirm(self, st, cutoff):
        """`CohortedRenewListener` after a refused signal call. A lease means that the server has
        no signal method.
        """
        from listener import Refused as APIRefused
        from reconnect import RETRY, classify

        try:
            found = self._plain_renewal(st, cutoff, True)
        except APIRefused as error:
            if classify(error) == RETRY:
                self.confirm_pending = True
            else:
                self.confirm_pending = False
            raise
        self.confirm_pending = False
        self.plain_only = False
        self.push.probe.unsupported()
        return found

    def _after_renewal(self, st) -> None:
        """Channel handling after a renewal (B8-8): no signal retires the channel; a new signal is
        refreshed on the open channel, and a changed topic reopens it.
        """
        import doorbell
        from listener import ListenerFailure

        if self.channel is None or getattr(self.channel, "is_socket", False):
            return  # the server's own socket needs no token
        if self.push.signal is None:
            self._retire()
            return
        channel = self.channel
        try:
            with self._request(st, HOSTED_DELIVERY_SECONDS, self.deadline):
                action = channel.refresh(self.push.signal)
        except ListenerFailure:
            self._retire_failed()
            return
        if action == doorbell.REOPEN:
            self._retire()

    def _renewal(self, store, st) -> None:
        """A scheduled renewal. A retry-type failure while the lease is live does not stop
        delivery (B8-24).
        """
        from listener import Refused as APIRefused
        from reconnect import RETRY, classify

        try:
            self._renew(st)
        except APIRefused as error:
            self.renew_soon = False
            if classify(error) != RETRY or not self.push.lease_live():
                if classify(error) == RETRY:
                    self._mark_failure(error)
                raise
            self._renewal_failed(error)
            self._note_deadline(store, st)
            if self.gave_up:
                # No answer on a plain lease: the attempt ends, as in 0.4.1 (C26.1). The next
                # one reads on the held lease while it lasts.
                raise
            return
        self._renewal_done(store, st)

    def _renewal_done(self, store, st) -> None:
        """After a good renewal. 0.4.1's own time-left check runs only here."""
        self.retry_index = 0
        self.renewal_failing = False
        self._settle_renewal()
        self._after_renewal(st)
        if self.guard is not None and time.monotonic() + HOSTED_RENEW_MARGIN >= self.push.deadline:
            self._expired(st, "insufficient_lease")
        self._note_deadline(store, st)

    def _mark_failure(self, error) -> float | None:
        """Note when a renewal failed. A 429, or a 503 with `Retry-After`, holds every lease call
        for the time the server asked (cut to 300 s), or for the backoff step (R-4, C27.1).
        Returns that wait, or None when the server asked for none.
        """
        from reconnect import BACKOFF_SECONDS

        now = time.monotonic()
        error.failed_at = now
        if not _asks_for_a_wait(error):
            return None
        hint = _retry_hint(error)
        if hint is None:
            wait = BACKOFF_SECONDS[min(self.retry_index, len(BACKOFF_SECONDS) - 1)]
        else:
            wait = min(hint, MAX_WAIT_HINT_SECONDS)
        self.hold_until = now + wait
        return wait

    def _renewal_failed(self, error) -> None:
        """Plan the next try (B8-24, C26.3, R-6). A plain 30 s lease gets none: it is delivered
        on until nearly over. A push lease is retried 5, 30, 120 and 300 s after each failure.
        """
        from reconnect import BACKOFF_SECONDS

        step = BACKOFF_SECONDS[min(self.retry_index, len(BACKOFF_SECONDS) - 1)]
        waited = self._mark_failure(error)
        self.retry_index += 1
        self.renewal_failing = True
        self.next_poll = 0.0  # the 1 s poll starts now (never two reads in one second)
        now = time.monotonic()
        self.retry_error = error
        self.retry_at = None
        if self.long_lease:
            if waited is not None:
                self.retry_at = self.hold_until  # also past the lease's renewal point
            else:
                latest = self.push.deadline - self._call_limits()[1] - 1
                at = min(now + step, latest)
                if at >= now + LEASE_SPACING_SECONDS:
                    self.retry_at = at
        # Release and acquire again only after a server answer that asked for no wait (C27.1).
        self.release_wanted = waited is None and _server_fault(error)
        # A lease that B8-27 has just shortened is polled instead.
        self.gave_up = (
            waited is None and not (self.long_lease or self.shortened) and _unanswered(error)
        )

    def _lease_ending(self, store, st) -> bool:
        """A renewal has failed and the lease is nearly over (C26.1). After a server answer: close,
        release, and acquire at once. Otherwise the attempt ends, as in 0.4.1, and the next one
        acquires first. False when this turn ends here.
        """
        now = time.monotonic()
        if self.retry_error is None or self.push.fence is None:
            return True
        if self.push.deadline - now >= END_SECONDS:
            return True
        if self.retry_at is not None and self.retry_at < min(self.push.deadline, now):
            return True  # a planned try that is due runs first
        if self.hold_until > now or not self.release_wanted:
            raise self.retry_error
        if now < self.last_lease_call + LEASE_SPACING_SECONDS:
            return False
        self._release_and_drop(st)
        return True

    def _release_and_drop(self, st) -> None:
        """Release our own lease, so the acquire that follows is not refused. When the release does
        not arrive, wait until the lease has ended on the server too. Never a takeover.
        """
        from listener import Refused as APIRefused

        self._retire()
        self.last_lease_call = time.monotonic()
        end = self.push.deadline
        cutoff = self.guard.deadline if self.guard is not None else end
        try:
            with self._request(st, RELEASE_SECONDS, cutoff):
                self.flush()
                self.client.request("ReleaseListener", self.params)
            reached = True
        except (APIRefused, ValueError, RecursionError) as error:
            reached = _release_reached(error)
        self._settle_renewal()
        if reached:
            self.drop_refused()
        else:
            self.hold_until = end + UNREACHED_WAIT_SECONDS
            self.push.expire()
            self._sync()
        self.acquire_until = 0.0
        self.acquire_after = 0.0
        self.acquire_attempts = 0

    def _renewal_wanted(self, live) -> bool:
        """Whether a renewal runs in this turn. The time of a planned retry or of a server-asked
        wait is always honoured (R-6). While a message waits, no renewal runs before the time
        rule (B8-28, C31.2). At the start of an attempt the first replay comes first.
        """
        now = time.monotonic()
        margin = self._margin()
        if now < self.hold_until:
            return False
        if self.retry_error is not None:
            if self.retry_at is None or now < self.retry_at:
                return False
        elif not self.push.renewal_due(margin):
            return False
        call, renewal = self._call_limits()
        if live["events"] or self.full_page:
            return now + max(margin, call + renewal) >= self.push.deadline
        return self.lease_replayed or self.push.deadline - now <= call + 1

    def _open_channel(self, st) -> None:
        """Open the doorbell channel (B8-6, B8-17). A failure only starts a backoff."""
        import doorbell
        from listener import ListenerFailure

        opened = []
        closing = doorbell.CLOSE_SECONDS if self.retired else 0
        try:
            with self._request(st, CHANNEL_OPEN_SECONDS + closing, self.deadline):
                self.flush()  # the old channel is closed before the new one opens (B8-8)
                opened.append(
                    doorbell.open_alerts(
                        self.push,
                        self.endpoint,
                        self.credential,
                        self.params["tenant"],
                        report=self.sink,
                        join_seconds=JOIN_SECONDS,
                        clock=_clock,
                        **HEARTBEAT_TIMES,
                    )
                )
        except ListenerFailure:
            self.retired.extend(opened)
            self.push.socket_failed()
            return
        except BaseException:
            # The waiter was replaced or ran out during the open: `close` shuts it (B8-20).
            self.retired.extend(opened)
            raise
        self.channel = opened[0]
        self.push.opened()

    def _channel_turn(self) -> None:
        """Step the open channel once (B8-6, B8-17, B8-18). A "close" or a "renew" closes it at
        once; whether the renewal may run yet is `_renewal_wanted`'s choice.
        """
        from listener import ListenerFailure

        try:
            events = self.channel.step(0.0)
        except ListenerFailure:
            self._retire_failed()
            return
        self.push.steady()
        action = self.push.events(events)
        if action == "close":
            self._retire()
        elif action == "renew":
            self._retire()
            self.renew_soon = True

    def _safety_due(self, st) -> bool:
        """B8-25: with a joined channel, one replay about once a minute, in case an alert was
        lost. Not while the wake cap holds messages back.
        """
        if self.safety_at is None or _clock() < self.safety_at or self.push.rings.ignoring:
            return False
        if self.retry_error is None and self.push.renewal_due(self._margin()):
            return False  # the renewal goes first
        now = time.time()
        return sum(now - t < WINDOW_SECONDS for t in st["wakes"]["window"]) < MAX_WAKES_PER_WINDOW

    def _replay(self, store, st, gen, kind, wait: int) -> None:
        """One replay page (B8-10, B8-19, C19.7). A generation reset with a cursor is saved and no
        page is recorded, at most three times in a row. Any other reset is refused.
        """
        import doorbell
        from listener import INPUT_WAKE_VERSION, cursor_valid, delivery_params, sequences

        live = st["live"]
        replay = delivery_params(
            self.params, INPUT_WAKE_VERSION, limit=PAGE_LIMIT, waitSeconds=wait
        )
        if live["cursor"] is not None:
            replay["cursor"] = live["cursor"]
        limit, cutoff = HOSTED_DELIVERY_SECONDS, self.deadline
        if self.retry_error is not None:
            # C26.2: after a failed renewal the call ends before the lease does.
            limit, cutoff = min(limit, self.deadline - time.monotonic() - 1), self.deadline - 1
        self.replayed_at = time.monotonic()
        with self._request(st, limit, cutoff):
            page = self.client.request("ReplayDeliveries", replay)
        if time.monotonic() >= self.deadline:
            self._expired(st, "expired_replay")
        cursor = doorbell.generation_reset(page)
        if cursor is not None and self.generation_resets < MAX_GENERATION_RESETS:
            self.generation_resets += 1
            live.update(cursor=cursor, events=[], reconnecting=None)
            store.save(st)
            if kind is not None:
                self.push.replayed(kind, events=0, limit=PAGE_LIMIT)
            self._replay_done(kind, 0)
            return
        if page.get("resetRequired") is not False or not cursor_valid(page.get("cursor")):
            raise Refused("replay_reset_or_invalid_page")
        self.generation_resets = 0
        sequences(page.get("events"), PAGE_LIMIT, INPUT_WAKE_VERSION)
        live.update(
            cursor=page["cursor"],
            events=page["events"],
            # As 0.4.1, a good replay ends Reconnecting; one set inside the attempt stays to
            # the wake while the page's messages are paced (plan 2.7).
            reconnecting=live.get("reconnecting") if self.keep_status and page["events"] else None,
        )
        waiter = st["lease"]
        if isinstance(waiter, dict) and waiter.get("gen") == gen:
            waiter["remote_deadline"] = self.deadline
        if self.reconnector is not None:
            self.reconnector.mark_healthy()
        self.reconnect_attempts = 0
        store.save(st)
        if kind is not None:
            self.push.replayed(kind, events=len(page["events"]), limit=PAGE_LIMIT)
        self._replay_done(kind, len(page["events"]))

    def _replay_done(self, kind, events: int) -> None:
        self.lease_replayed = True
        # With a channel, a full page asks for one more page: those messages wait too.
        self.full_page = kind is not None and events == PAGE_LIMIT
        self.safety_at = (
            _clock()
            + SAFETY_SECONDS
            + self.jitter.uniform(-SAFETY_JITTER_SECONDS, SAFETY_JITTER_SECONDS)
        )

    def _replay_turn(self, store, st, gen, live) -> None:
        """One replay when no message waits: 0.4.1's 3 s poll without a channel; the replays
        the channel asks for, and the safety check, with one.
        """
        if live["events"] or not self.push.lease_live():
            return
        now = time.monotonic()
        if self.retry_error is not None and (
            self.deadline - now - 1 < min(1.0, self._call_limits()[0])
            or (self.replayed_at is not None and now - self.replayed_at < 1)
        ):
            return
        if self.channel is None:
            if now >= self.next_poll:
                every = FAILING_REPLAY_SECONDS if self.renewal_failing else POLL_REPLAY_SECONDS
                self.next_poll = now + every
                self._replay(store, st, gen, None, 0)
            return
        kind = self.push.replay_due()
        if kind is None and self._safety_due(st):
            kind = "safety"
        if kind is not None:
            self._replay(store, st, gen, kind, 0)

    def step(self, store, st, gen, surface):  # noqa: PLR0912, PLR0915
        from listener import (
            A2AClient,
            listener_endpoint,
            load_credential,
            sequences,
        )

        self.reference = None
        live = st["live"]
        if live.get("failed"):
            return None
        if self.arm != st["arm_id"]:
            self.close()
        if self.client is None:
            endpoint = listener_endpoint()
            if live.get("origin") != (endpoint.origin if endpoint.tls else None):
                raise Refused("listener_origin_changed")
            key = Path.home() / LISTENER_KEY
            if endpoint.tls:
                _, key = hosted_store_binding(store.wake, endpoint, live["tenant"])
                if self.guard is not None:
                    self.key = key
                    self.identity = enrollment_identity(key)
            credential = load_credential(key)

            class BoundedClient(A2AClient):
                budget = LOCAL_REQUEST_SECONDS

                def request(self, method, params, timeout=None):
                    current_budget = self.budget if timeout is None else timeout
                    return super().request(method, params, timeout=current_budget)

            self.client = BoundedClient(credential, endpoint)
            self.endpoint, self.credential = endpoint, credential
            self.params = {"tenant": live["tenant"]}
            self.arm = st["arm_id"]
            self._attach(store)
        if self.push is None:
            self._attach(store)
        self.gen = gen
        self._clock_check()
        if not self._lease_ending(store, st):
            return None
        held = self.push.fence is not None and self.push.lease_live()
        if not held and not self._acquire(store, st):
            return None
        # A renewal that is due but waits for the first replay or for a message still lets the
        # held lease deliver, as 0.4.1's order is renewal, replay, fetch.
        held_back = False
        if self.push.fence is not None:
            if self._renewal_wanted(live):
                self._renewal(store, st)
            else:
                held_back = self.retry_error is None and self.push.renewal_due(self._margin())
        self._sync()
        sequences(live["events"], PAGE_LIMIT)
        # The server's fetch answer decides. With wake off it says "not available", and the
        # event is dropped (R34.1).
        if self.push.rings.ignoring:
            self._retire()  # 30 empty rings: no channel, and the 0.4.1 poll, for the hour (B8-9)
        if self.channel is not None:
            self._channel_turn()
        # L-1 (F1): after the attempt's first replay, the renewal comes before any other replay.
        if (
            self.renew_soon
            and self.lease_replayed
            and not (live["events"] or self.full_page)
            and self.retry_error is None
            and time.monotonic() >= self.hold_until
        ):
            return None
        self._replay_turn(store, st, gen, live)
        # While a renewal is failed or waits its turn, a message is fetched while the lease runs.
        relaxed = self.retry_error is not None or held_back
        event_id = self._fetch_turn(store, st, gen, surface, live, relaxed)
        if event_id is None:
            self._open_if_due(st)
        return event_id if time.monotonic() < self.deadline else None

    def _open_if_due(self, st) -> None:
        """Open the channel once the lease's first replay has run (C23.2)."""
        if (
            self.channel is None
            and self.lease_replayed
            and self.push.socket_due()
            and self.push.lease_live()
        ):
            self._open_channel(st)

    def _fetch_turn(self, store, st, gen, surface, live, relaxed: bool = False):
        """Fetch and claim the first queued event. A wake is never held up by a channel open. The
        message is marked done only before the earlier of the lease end and the waiter's end
        (B8-29); the guard cuts the fetch's time limit to the same.
        """
        from listener import INPUT_WAKE_VERSION, delivery_params, fetch_available

        fetch_margin = HOSTED_RENEW_MARGIN if self.guard and not relaxed else 1
        started = time.monotonic()
        if (
            not live["events"]
            or started + fetch_margin >= self.deadline
            or started + 1 >= self.waiter_end  # less than 1 s left: not sent (C28.3)
        ):
            return None
        now = time.time()
        if st["last_dispatch_at"] is not None and now - st["last_dispatch_at"] < COOLDOWN_SECONDS:
            return None
        if sum(now - t < WINDOW_SECONDS for t in st["wakes"]["window"]) >= MAX_WAKES_PER_WINDOW:
            return None
        event = live["events"][0]
        with self._request(st, HOSTED_DELIVERY_SECONDS, self.deadline):
            result = self.client.request(
                "FetchDelivery",
                delivery_params(self.params, INPUT_WAKE_VERSION, sequence=event["sequence"]),
            )
        if time.monotonic() >= self.deadline:
            self._expired(st, "invalid_or_expired_fetch")
        if time.monotonic() >= self.waiter_end:
            return None  # the message waits for the next waiter
        available = fetch_available(result, event, require_reference=event["kind"] != "canceled")
        live["events"].pop(0)
        event_id = None
        if available and event["kind"] != "canceled":
            if not isinstance(result.get("task"), dict):
                raise Refused("invalid_fetch_payload")
            self.reference = result["reference"]
            # A separate opaque ID keeps real event metadata out of host output.
            st["pending"].append("evt_" + secrets.token_hex(16))
            event_id = claim_next(store, st, gen, surface, now)
        if event_id is not None:
            live["reconnecting"] = None  # the wake returns the status (R21.3)
            self.keep_status = False
        store.save(st)
        return event_id


# ---------------------------------------------------------------- transitions


def discard_pending(store: SessionStore, st: dict, why: str) -> int:
    count = 0
    for event_id in st["pending"]:
        store.journal("discard", event_id, why=why)
        remember_seen(st, event_id)
        set_last_event(st, event_id, "discarded", f"discarded_{why}")
        count += 1
    st["pending"] = []
    st["counters"]["discarded"] += count
    return count


def do_stop(store: SessionStore, st: dict, reason: str) -> int:
    st["live"] = None
    st["state"] = "stopped"
    st["stop_reason"] = reason
    st["generation"] += 1
    st["lease"] = None
    discarded = discard_pending(store, st, "stop")
    return discarded


def do_close(st: dict) -> None:
    st["state"] = "closed"
    st["generation"] += 1
    st["lease"] = None


def live_phase(st: dict, now: float) -> str:
    if st["state"] != "armed" or not isinstance(st["live"], dict):
        return st["state"]
    if st["live"].get("failed"):
        return "failed"
    waiter = st.get("lease")
    if isinstance(waiter, dict) and waiter.get("gen") == st["generation"]:
        deadline = waiter.get("remote_deadline")
        if (
            type(deadline) in (float, int)
            and time.monotonic() < deadline < float("inf")
            and lease_live(waiter, now)
        ):
            return "ready"
    if st.get("last_outcome") == "waiter_expired":
        return "expired"
    return "starting"


def do_listen(
    store: SessionStore,
    st: dict,
    host: dict | None,
    now: float,
    max_wakes: int | None = None,
) -> tuple[str, dict]:
    surface, probe, rearm = "hook", False, "stop"
    host_pid_value = host["pid"] if host else None
    if st["state"] == "armed" and st["surface"] == surface:
        phase = live_phase(st, now)
        if phase == "failed":
            return phase, {"reason": st["live"].get("failure_reason")}
        return phase, {"surface": surface, "probe": st["probe"], "rearm": st["rearm"]}
    from listener import UUID, ListenerFailure, listener_endpoint, load_credential, read_private
    from listener import Refused as APIRefused

    try:
        endpoint = listener_endpoint()
        if endpoint.tls:
            tenant, key = hosted_store_binding(store.wake, endpoint)
        else:
            tenant = read_private(store.wake / "listener.tenant", 80).decode().strip()
            if not re.fullmatch(f"{UUID}/{UUID}", tenant):
                return "refused", {"reason": "tenant_config"}
            key = Path.home() / LISTENER_KEY
        load_credential(key)
    except ListenerFailure as error:
        return "refused", {"reason": error.reason}
    except (OSError, ValueError, APIRefused):
        return "refused", {"reason": "tenant_config"}
    discarded = discard_pending(store, st, "before_listen")
    st["live"] = {"tenant": tenant, "cursor": None, "events": []}
    if endpoint.tls:
        st["live"]["origin"] = endpoint.origin
    st["state"] = "armed"
    st["surface"] = surface
    st["rearm"] = rearm
    st["probe"] = probe
    st["arm_id"] = secrets.token_hex(8)
    st["armed_at"] = now_iso(now)
    st["wakes"]["arm"] = 0
    st["max_wakes"] = max_wakes
    st["stop_reason"] = None
    st["last_outcome"] = None
    st["lease"] = None
    st["host_pid"] = host_pid_value
    st["host_start"] = host["start"] if host else None
    st["cwd"] = host["cwd"] if host else None
    st["generation"] += 1
    return "starting", {"surface": surface, "probe": probe, "rearm": rearm, "discarded": discarded}


def do_session_start(store: SessionStore, st: dict, source: object, host: dict | None) -> None:
    stale = source in ("startup", "resume")
    if host is not None and st.get("host_pid") is not None:
        stale = stale or st["host_pid"] != host["pid"] or st.get("host_start") != host["start"]
    if not stale:
        return
    discard_pending(store, st, "session_start")
    old_seen = list(st["seen"])
    channel = st.get("channel")
    stale_resets = st["counters"]["stale_resets"] + 1
    generation = st["generation"] + 1
    counters = st["counters"]
    fresh = default_state()
    fresh["seen"] = old_seen
    fresh["channel"] = channel
    fresh["generation"] = generation
    fresh["counters"] = counters
    fresh["counters"]["stale_resets"] = stale_resets
    st.clear()
    st.update(fresh)


def do_gc(store: SessionStore, now: float) -> None:
    hosts = store.wake / "hosts"
    if hosts.is_dir() and not is_link(hosts):
        for name in os.listdir(hosts):
            pid_text = name[:-5] if name.endswith(".json") else ""
            if pid_text.isdigit() and not pid_alive(int(pid_text)):
                # Windows: a file another process holds open stays; gc tries again next time.
                with contextlib.suppress(*GONE_OR_HELD):
                    os.unlink(hosts / name)
    sessions = store.wake / "sessions"
    if not sessions.is_dir() or is_link(sessions):
        return
    entries: list[tuple[float, Path, bool, bool]] = []
    for name in os.listdir(sessions):
        path = sessions / name
        if name == store.sid or not path.is_dir() or is_link(path):
            continue
        try:
            mtime = os.lstat(path / "state.json").st_mtime
            state = read_json_bounded(path / "state.json", STATE_MAX_BYTES)
        except (OSError, Refused):
            state = None
            mtime = os.lstat(path).st_mtime
        if not isinstance(state, dict):
            state = {}
        live = state.get("state") == "armed" and lease_live(state.get("lease"), now)
        stale = state.get("state") in ("closed", "idle", "stopped") and now - mtime > GC_AGE_SECONDS
        entries.append((mtime, path, live, stale))
    total = len(entries) + 1
    for _mtime, path, live, stale in sorted(entries, key=lambda item: item[0]):
        if live:
            continue
        if stale or total > MAX_SESSIONS:
            shutil.rmtree(path, ignore_errors=True)
            forget_reclaimed_scope(store, path)
            total -= 1


def observe_stop(store: SessionStore, st: dict, now: float) -> bool:
    """Count the oldest unobserved dispatch as handled: the turn after a dispatch has ended.

    The count is for diagnosis only. It does not prove the user saw the message, and it can be
    early by one when the user's own turn ends between a dispatch and its wake turn.
    """
    if not st["dispatched_unobserved"]:
        return False
    event_id, *rest = st["dispatched_unobserved"]
    st["dispatched_unobserved"] = rest
    store.journal("turn", event_id)
    st["counters"]["turn_observed"] += 1
    last = st.get("last_event") or {}
    if last.get("id") == event_id:
        set_last_event(
            st,
            event_id,
            "turn_observed",
            "turn_observed",
            turn_observed_at=now_iso(now),
        )
    return True


def claim_next(
    store: SessionStore, st: dict, gen: int | None, surface: str, now: float
) -> str | None:
    if st["state"] != "armed" or st["surface"] != surface:
        return None
    if surface == "hook" and st["generation"] != gen:
        return None
    if not st["pending"]:
        return None
    return _claim(store, st, surface, now)


def _claim(store: SessionStore, st: dict, surface: str, now: float) -> str | None:
    cap = st.get("max_wakes")
    if cap is not None and st["wakes"]["arm"] >= cap:
        # Defensive: the waiter stops right after the capped wake, so this is normally unreachable.
        do_stop(store, st, "cap")
        store.save(st)
        return None
    last = st["last_dispatch_at"]
    if last is not None and now - last < COOLDOWN_SECONDS:
        return None
    window = [t for t in st["wakes"]["window"] if now - t < WINDOW_SECONDS]
    if len(window) >= MAX_WAKES_PER_WINDOW:
        st["wakes"]["window"] = window
        return None
    event_id = st["pending"].pop(0)
    store.journal("dispatch", event_id, surface=surface, gen=st["generation"])
    st["counters"]["dispatch_attempted"] += 1
    st["last_dispatch_at"] = now
    st["wakes"]["arm"] += 1
    st["wakes"]["window"] = [*window, now]
    st["dispatched_unobserved"] = [*st["dispatched_unobserved"], event_id][-DISPATCH_HISTORY:]
    set_last_event(
        st, event_id, "dispatch_attempted", "dispatched", dispatch_attempted_at=now_iso(now)
    )
    return event_id


# ---------------------------------------------------------------- output rendering


def _fmt(value: object) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def render(name: str, pairs: list[tuple[str, object]], trigger: str | None = None) -> str:
    head = " ".join([name, *(f"{key}={_fmt(value)}" for key, value in pairs)])
    if trigger:
        return f"{head}\ntrigger: {trigger}"
    return head


def failure_text(reason: object) -> tuple[str, str]:
    from listener import failure_message, safe_reason

    if reason == HOSTED_ACQUIRE_FAILURE_REASON:
        return (
            HOSTED_ACQUIRE_FAILURE_REASON,
            "Cohorted.ai did not complete listener lease acquisition. "
            "Check server request latency.",
        )
    return safe_reason(reason), failure_message(reason)


def render_failure(name: str, pairs: list[tuple[str, object]], reason: object) -> str:
    safe_reason, message = failure_text(reason)
    return f"{render(name, [*pairs, ('reason', safe_reason)])}\n{message}"


def status_pairs(st: dict, now: float) -> list[tuple[str, object]]:
    counters = st["counters"]
    alive = lease_live(st.get("lease"), now)
    if alive:
        waiter = "alive"
    elif st.get("last_outcome") == "waiter_expired":
        waiter = "expired"
    else:
        waiter = "none"
    via = st["lease"].get("via") if alive and isinstance(st["lease"], dict) else None
    last = st.get("last_event") if isinstance(st.get("last_event"), dict) else {}
    return [
        ("state", live_phase(st, now)),
        ("surface", st["surface"]),
        ("source", "live" if st["live"] is not None else "fixture"),
        ("live_failed", bool(st["live"] and st["live"].get("failed"))),
        ("probe", "on" if st["probe"] else "off"),
        ("rearm", st["rearm"]),
        ("waiter", waiter),
        ("via", via),
        ("gen", st["generation"]),
        ("bind", "hosts" if st["host_pid"] is not None else "terminal"),
        ("host_pid", st["host_pid"]),
        ("received", counters["received"]),
        ("dispatch_attempted", counters["dispatch_attempted"]),
        ("turn_observed", counters["turn_observed"]),
        ("discarded", counters["discarded"]),
        ("deferred", counters["deferred"]),
        ("rejected", counters["rejected"]),
        ("stale_resets", counters["stale_resets"]),
        ("last_event", last.get("id")),
        ("last_stage", last.get("stage")),
        ("last_outcome", last.get("outcome")),
        ("last_dispatch_at", st["last_dispatch_at"]),
        ("probe_ran_at", st["probe_ran_at"]),
    ]


# ---------------------------------------------------------------- data dir and sessions


def resolve_data_base(arg: str | None) -> Path | None:
    raw = arg or os.environ.get("CLAUDE_PLUGIN_DATA", "")
    return Path(raw) if os.path.isabs(raw) else None


def key_root(base: Path, endpoint, tenant: str | None) -> Path:
    """The state folder to use for `tenant` with the data folder `base`.

    The key line may have saved the key under the data folder of the other way of installing.
    Own folder first; else the other one if it has this tenant, this agent or any saved key.
    The key, lease and replay state of a tenant all stay in the folder chosen here.
    """
    import cohorted_setup

    def rank(root: Path) -> int:
        saved = cohorted_setup.saved_tenants(root, endpoint)
        if tenant in saved:
            return 3
        agent = tenant.partition("/")[2] if tenant else None
        if agent and any(item.endswith(f"/{agent}") for item in saved):
            return 2
        return 1 if saved else 0

    roots = cohorted_setup.claude_roots(base)
    return roots[0] if len(roots) == 1 else max(roots, key=rank)  # a tie keeps the own folder


def resolve_base(base: Path) -> Path:
    from listener import ListenerFailure, hosted_enrollment, listener_endpoint, read_private
    from listener import Refused as APIRefused

    try:
        endpoint = listener_endpoint()
        if endpoint.tls:
            try:
                tenant = read_private(base / "wake" / "listener.tenant", 80).decode().strip()
            except (OSError, ValueError, APIRefused):
                raise ListenerFailure("tenant_config") from None
            base, _ = hosted_enrollment(key_root(base, endpoint, tenant), endpoint, tenant)
        return base
    except ListenerFailure as error:
        raise Refused(error.reason) from None
    except APIRefused:
        raise Refused("enrollment_required") from None


def hosted_store_binding(wake, endpoint, expected_tenant=None):
    from listener import UUID, ListenerFailure, hosted_enrollment

    directory = wake.parent
    match = re.fullmatch(f"({UUID})-({UUID})", directory.name)
    if not match or len(directory.parents) < ENROLLMENT_PARENT_DEPTH:
        raise ListenerFailure("enrollment_required")
    tenant = "/".join(match.groups())
    if expected_tenant is not None and tenant != expected_tenant:
        raise ListenerFailure("enrollment_required")
    enrolled, key = hosted_enrollment(directory.parents[2], endpoint, tenant)
    if enrolled != directory or directory.parents[2].name != STATE_ROOT:
        raise ListenerFailure("enrollment_required")
    return tenant, key


def disabled(base: Path) -> bool:
    try:
        os.lstat(base / "wake" / "DISABLED")
    except FileNotFoundError:
        return False
    return True


def wake_epoch(wake: Path) -> str | None:
    value = read_json_bounded(wake / "epoch.json", 128)
    if value is not None and not isinstance(value, str):
        raise Refused("bad_epoch")
    return value


def dispatch_allowed(store: SessionStore, st: dict) -> bool:
    return not disabled(store.control_wake.parent) and st["wake_epoch"] == wake_epoch(
        store.control_wake
    )


def emit_wake(stream, data: bytes) -> bool:
    # Wake frames fit within PIPE_BUF. A full host pipe must not delay stop.
    fd = stream.fileno()
    if WINDOWS:
        # shortcut: a blocking write on Windows; a wake frame is small. Revisit if a full host
        # pipe ever delays stop.
        try:
            return os.write(fd, data) == len(data)
        except OSError:
            return False
    blocking = os.get_blocking(fd)
    try:
        os.set_blocking(fd, False)
        return os.write(fd, data) == len(data)
    except OSError:
        return False
    finally:
        os.set_blocking(fd, blocking)


def existing_store(base: Path, sid: str, control_wake: Path | None = None) -> SessionStore | None:
    wake = base / "wake"
    for path in (control_wake or wake, wake, wake / "sessions", wake / "sessions" / sid):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            raise Refused("symlink")
        if control_wake is not None and control_wake != wake and not private_dir_info(path, info):
            raise Refused("bad_scope")
    return SessionStore(wake, sid, control_wake)


def ensure_store(base: Path, sid: str, control_wake: Path | None = None) -> SessionStore:
    base.mkdir(parents=True, exist_ok=True)
    ensure_private_dir(base, chmod=False)
    wake = base / "wake"
    ensure_private_dir(control_wake or wake)
    ensure_private_dir(wake)
    ensure_private_dir(wake / "sessions")
    ensure_private_dir(wake / "hosts")
    store = SessionStore(wake, sid, control_wake)
    ensure_private_dir(store.root)
    return store


def control_scope(base: Path, sid: str) -> Path:
    from listener import UUID, read_private, require_private_directories
    from listener import Refused as APIRefused

    wake = base / "wake"
    scopes = wake / "scopes"
    try:
        require_private_directories(wake, scopes)
        selected = json.loads(read_private(scopes / f"{sid}.json", 256))
    except FileNotFoundError:
        return base
    except (APIRefused, OSError, ValueError, RecursionError):
        raise Refused("bad_scope") from None
    if not isinstance(selected, str) or not re.fullmatch(
        rf"[a-f0-9]{{64}}/{UUID}-{UUID}", selected
    ):
        raise Refused("bad_scope")
    import cohorted_setup

    # The folder that holds this session's state, so that status and stop use what listen used.
    roots = cohorted_setup.claude_roots(base)
    state = Path("origins", selected, "wake", "sessions", sid)
    root = next((each for each in roots if (each / state).is_dir()), roots[0])
    scope = root / "origins" / selected
    try:
        require_private_directories(root, root / "origins", scope.parent, scope)
    except FileNotFoundError:
        # A deleted scope has no reachable session state.
        return scope
    except (APIRefused, OSError):
        raise Refused("bad_scope") from None
    return scope


def record_scope(store: SessionStore) -> None:
    base = store.control_wake.parent
    scope = store.wake.parent
    # Keep hosted pointers out of the loopback session GC roster.
    scopes = store.control_wake / "scopes"
    pointer = scopes / f"{store.sid}.json"
    if scope == base:
        if control_scope(base, store.sid) != base:
            with contextlib.suppress(*GONE_OR_HELD):
                pointer.unlink()
        return
    ensure_private_dir(scopes)
    write_private(pointer, _encode(f"{scope.parent.name}/{scope.name}"))


def forget_reclaimed_scope(store: SessionStore, path: Path) -> None:
    if store.wake == store.control_wake or path.exists() or not SESSION_ID_RE.fullmatch(path.name):
        return
    with contextlib.suppress(OSError, Refused):
        if control_scope(store.control_wake.parent, path.name) == store.wake.parent:
            (store.control_wake / "scopes" / f"{path.name}.json").unlink()


def active_scope(store: SessionStore, st: dict) -> bool:
    from listener import Refused as APIRefused
    from listener import active_enrollment, listener_endpoint

    live = st["live"]
    base = store.control_wake.parent
    try:
        endpoint = listener_endpoint()
        if not endpoint.tls:
            return (
                not live.get("origin")
                and store.wake == store.control_wake
                and control_scope(base, store.sid) == base
            )
        scope = store.wake.parent
        return (
            live.get("origin") == endpoint.origin
            and resolve_base(base) == scope
            and control_scope(base, store.sid) == scope
            and active_enrollment(scope.parents[2], endpoint, live["tenant"])
        )
    except (APIRefused, Refused, OSError):
        return False


def write_host_file(store: SessionStore, sid: str, host: dict) -> None:
    record = {
        "session_id": sid,
        "host_pid": host["pid"],
        "host_start": host["start"],
        "cwd": host["cwd"],
        "at": now_iso(),
    }
    write_private(store.hosts / f"{host['pid']}.json", _encode(record))


def note_command(st: dict, command_name: str | None) -> None:
    if not command_name or st.get("observed_command_name"):
        return
    if OPERATION_NAME_RE.fullmatch(command_name):
        st["observed_command_name"] = command_name


def parse_listen_args(tokens: list[str]) -> tuple[str | None, int | None, str | None]:
    """Parse `[live] [<tenant>] [--max-wakes <N>]` in any order (plan 5.6).

    Returns (tenant, max_wakes, problem). A problem is the fixed text to show; nothing starts.
    """
    from listener import UUID

    tenant: str | None = None
    max_wakes: int | None = None
    seen_live = False
    index = 0
    while index < len(tokens):
        word = tokens[index]
        if word == "--max-wakes":
            value = tokens[index + 1] if index + 1 < len(tokens) else ""
            if (
                max_wakes is not None
                or not re.fullmatch(r"[1-9][0-9]{0,3}", value)
                or int(value) > MAX_WAKES_LIMIT
            ):
                return None, None, WAKE_CAP_USAGE
            max_wakes = int(value)
            index += 2
            continue
        if word.startswith("--max"):
            return None, None, WAKE_CAP_USAGE
        if word == "live" and not seen_live:
            seen_live = True
        elif tenant is None and re.fullmatch(f"{UUID}/{UUID}", word):
            tenant = word
        else:
            return None, None, LISTEN_USAGE
        index += 1
    return tenant, max_wakes, None


def listen_refusal(reason: str, text: str) -> str:
    return f"{render(LINE_LISTEN, [('result', 'refused'), ('reason', reason)])}\n{text}"


def _armed_session_exists(base: Path) -> bool:
    """True when any session in this plugin data folder is armed (plan 5.6)."""
    paths = list((base / "wake" / "sessions").glob("*/state.json"))
    origins = base / STATE_ROOT / "origins"
    if origins.is_dir() and not is_link(origins):
        paths.extend(origins.glob("*/*/wake/sessions/*/state.json"))
    # This data folder's sessions that keep their state under the other install's folder.
    for pointer in (base / "wake" / "scopes").glob("*.json"):
        with contextlib.suppress(OSError, Refused):
            scope = control_scope(base, pointer.stem)
            paths.append(scope / "wake" / "sessions" / pointer.stem / "state.json")
    for path in paths:
        try:
            state = read_json_bounded(path, STATE_MAX_BYTES)
        except (OSError, Refused):
            continue
        if isinstance(state, dict) and state.get("state") == "armed":
            return True
    return False


def set_listen_tenant(base: Path, tenant: str) -> str | None:
    """Make `tenant` the workspace of this data folder. Return refusal text, or None if set.

    The tenant file sets the storage scope for every session, so it is replaced only when no
    session here is armed (plan 5.6, S7).
    """
    from listener import Refused as APIRefused
    from listener import active_enrollment, listener_endpoint, read_private

    wake = base / "wake"
    path = wake / "listener.tenant"
    try:
        current: str | None = read_private(path, 80).decode().strip()
    except (OSError, ValueError, APIRefused):
        current = None
    if current == tenant:
        return None
    if _armed_session_exists(base):
        return listen_refusal("tenant_busy", TENANT_BUSY_TEXT)
    try:
        endpoint = listener_endpoint()
    except APIRefused:
        return render_failure(LINE_LISTEN, [("result", "refused")], "tenant_config")
    if endpoint.tls and not active_enrollment(key_root(base, endpoint, tenant), endpoint, tenant):
        return render_failure(LINE_LISTEN, [("result", "refused")], "enrollment_required")
    base.mkdir(parents=True, exist_ok=True)
    ensure_private_dir(base, chmod=False)
    ensure_private_dir(wake)
    write_private(path, f"{tenant}\n".encode())
    return None


def old_root_hint(base: Path) -> str | None:
    """Name an older listener folder by existence only; never open, move or delete it (plan 3.2)."""
    if os.path.lexists(base / OLD_STATE_ROOT) and not os.path.lexists(base / STATE_ROOT):
        return OLD_ROOT_HINT
    return None


def status_sentences(st: dict) -> list[str]:
    """Plain sentences after the COHORTED_STATUS line (plan 5.4, 5.2)."""
    lines: list[str] = []
    cap = st.get("max_wakes")
    count = st["wakes"]["arm"]
    if st["state"] == "armed" or st.get("stop_reason") == "cap":
        lines.append(
            f"Wakes so far: {count} (no cap)."
            if cap is None
            else f"Wakes so far: {count} of {cap}."
        )
    live = st["live"] if isinstance(st["live"], dict) else {}
    if st["state"] == "armed" and live.get("reconnecting") and not live.get("failed"):
        lines.append(RECONNECTING_TEXT)
    if st["state"] != "armed" and st.get("stop_reason") == "cap":
        lines.append(f"Stopped: reached the wake cap ({cap}).")
    return lines


def op_listen(
    base: Path,
    sid: str,
    tokens: list[str],
    host: dict | None,
    command: str | None,
    *,
    control_wake: Path | None = None,
) -> str:
    _tenant, max_wakes, problem = parse_listen_args(tokens)
    if problem is not None:
        return listen_refusal("usage", problem)
    store = ensure_store(base, sid, control_wake)
    if host is not None:
        write_host_file(store, sid, host)
    now = time.time()
    with bounded_lock(store.control_wake / "dispatch.lock"), store.lock():
        if disabled(store.control_wake.parent):
            return render(LINE_LISTEN, [("result", "refused"), ("reason", "disabled")])
        st = store.load()
        epoch = wake_epoch(store.control_wake)
        if st["wake_epoch"] != epoch:
            do_stop(store, st, "disabled")
            st["wake_epoch"] = epoch
        note_command(st, command)
        # A live session keeps the cap it started with. A failed one shows its reason instead.
        if (
            max_wakes is not None
            and st["state"] == "armed"
            and st["surface"] == "hook"
            and live_phase(st, now) != "failed"
        ):
            return listen_refusal("already_listening", ALREADY_CAP_TEXT)
        result, fields = do_listen(store, st, host, now, max_wakes)
        store.save(st)
        if result in {"starting", "ready"}:
            record_scope(store)
        do_gc(store, now)
    if result in {"refused", "failed"}:
        return render_failure(LINE_LISTEN, [("result", result)], fields["reason"])
    pairs: list[tuple[str, object]] = [
        ("result", result),
        ("surface", fields["surface"]),
        ("probe", "on" if fields["probe"] else "off"),
        ("rearm", fields["rearm"]),
    ]
    if fields["surface"] == "channel":
        pairs.append(("channel_registration", "unverified"))
    if st["live"] is not None:
        pairs.append(("source", "live"))
    if "discarded" in fields:
        pairs.append(("discarded_before_listen", fields["discarded"]))
    return render(LINE_LISTEN, pairs)


def op_status(
    base: Path, sid: str, command: str | None, *, control_wake: Path | None = None
) -> str:
    store = existing_store(base, sid, control_wake)
    if store is None:
        return render(LINE_STATUS, [("state", "idle"), ("waiter", "none")])
    now = time.time()
    with bounded_lock(store.control_wake / "dispatch.lock", shared=True), store.lock():
        st = store.load()
        if st["state"] == "armed" and not dispatch_allowed(store, st):
            do_stop(store, st, "disabled")
            store.save(st)
        before = st.get("observed_command_name")
        note_command(st, command)
        if st.get("observed_command_name") != before:
            store.save(st)
        pairs = status_pairs(st, now)
        if st["state"] != "armed" and st.get("stop_reason") == "cap":
            pairs.append(("stop_reason", "cap"))
        sentences = status_sentences(st)
        if st["state"] == "armed" and isinstance(st["live"], dict) and st["live"].get("failed"):
            text = render_failure(LINE_STATUS, pairs, st["live"].get("failure_reason"))
        else:
            text = render(LINE_STATUS, pairs)
    return "\n".join([text, *sentences])


def op_stop(base: Path, sid: str, command: str | None) -> str:
    store = existing_store(base, sid)
    if store is None:
        return render(LINE_STOP, [("result", "not_armed")])
    with store.lock():
        st = store.load()
        note_command(st, command)
        if st["state"] != "armed":
            store.save(st)
            return render(LINE_STOP, [("result", "not_armed")])
        discarded = do_stop(store, st, "user")
        store.save(st)
    return render(LINE_STOP, [("result", "stopped"), ("discarded", discarded)])


# ---------------------------------------------------------------- guided setup
#
# A listen with no saved key leaves a marker for this session. The `Stop` hook waits for the
# person's key mark press, saves the key and then listens as usual. The store is not armed before
# that: there is no enrollment to arm it with.


def setup_marker(base: Path, sid: str) -> Path:
    return base / "wake" / "setup" / f"{sid}.json"


def read_setup(base: Path, sid: str) -> dict | None:
    """This session's waiting setup, unless it is older than a setup may wait."""
    try:
        marker = read_json_bounded(setup_marker(base, sid), 4096)
        if not isinstance(marker, dict) or not isinstance(marker.get("gen"), int):
            return None
        import cohorted_setup  # only a session with a marker needs it

        # Longer than the wait itself, so that the waiter says "no answer" before this ends it.
        wait = cohorted_setup.SETUP_SECONDS + cohorted_setup.SETUP_GRACE_SECONDS
        fresh = time.time() - marker["at"] <= wait + 120
    except (OSError, Refused, KeyError, TypeError):
        return None
    return marker if fresh else None


def write_setup(base: Path, sid: str, marker: dict) -> None:
    ensure_private_dir(base, chmod=False)
    ensure_private_dir(base / "wake")
    ensure_private_dir(base / "wake" / "setup")
    write_private(setup_marker(base, sid), _encode(marker))


def end_setup(base: Path, sid: str) -> None:
    with contextlib.suppress(*GONE_OR_HELD):
        remove_file(setup_marker(base, sid))


def setup_listen(  # noqa: PLR0911 (one gate per reason to listen as before)
    base: Path, sid: str, tokens: list[str]
) -> int | None:
    """A listen with no saved key starts a setup. None: listen as usual."""
    from listener import Refused as APIRefused
    from listener import active_enrollment, listener_endpoint, read_private

    tenant, max_wakes, problem = parse_listen_args(tokens)
    if problem is not None:
        return None
    try:
        endpoint = listener_endpoint()
        if not endpoint.tls or _armed_session_exists(base):
            return None
        current = tenant
        if current is None:
            with contextlib.suppress(OSError, ValueError, APIRefused):
                current = read_private(base / "wake" / "listener.tenant", 80).decode().strip()
        root = key_root(base, endpoint, current)
        if current and active_enrollment(root, endpoint, current):
            return None
    except (APIRefused, Refused, OSError, ValueError):
        return None  # the usual listen shows its own fixed reason
    import cohorted_setup

    try:
        found = cohorted_setup.usable_tenant(root, endpoint, "claude-code", tenant)
        if found is None:
            result = cohorted_setup.begin_setup(base / STATE_ROOT, endpoint, "claude-code")
            if result is None:
                return None
            if result["state"] == "waiting":
                marker = read_setup(base, sid)
                write_setup(
                    base,
                    sid,
                    {
                        "at": time.time(),
                        "gen": marker["gen"] + 1 if marker else 0,
                        "max_wakes": max_wakes,
                    },
                )
                context = [render(LINE_LISTEN, [("result", "setup")])]
                if not result["asked"]:
                    values = cohorted_setup.SETUP_VALUES.format(**result["values"])
                    context.append(f"Call {SETUP_TOOL} once. {values}")
                context.append(
                    "Write no text before your tool calls. "
                    "Then show these lines to the user once, exactly, as your last message:"
                )
                context += result["lines"]
                sys.stdout.write(expansion_output("\n".join(context), " ".join(result["lines"])))
                return 0
            found = result["tenant"]
        refusal = set_listen_tenant(base, found) if found else None
    except cohorted_setup.Refusal as stopped:
        refusal = f"{render(LINE_LISTEN, [('result', 'refused'), ('reason', 'setup')])}\n{stopped}"
    except (APIRefused, Refused, OSError, ValueError):
        return None  # the usual listen shows its own fixed reason
    if refusal is None:
        return None
    sys.stdout.write(expansion_output(refusal))
    return 0


def hook_setup(base: Path, sid: str, marker: dict, payload: dict) -> int:
    """The `Stop` waiter of a setup. Exit 2 wakes the model with a fixed failure text."""
    import cohorted_setup
    from listener import listener_endpoint

    gen = marker["gen"] + 1
    write_setup(base, sid, {**marker, "gen": gen})
    host = host_pid()

    def stopped() -> bool:
        current = read_setup(base, sid)
        return bool(
            _STOP_SIGNALS["seen"]
            or orphaned()
            or not pid_alive(host)
            or disabled(base)
            or current is None
            or current["gen"] != gen
        )

    def refused(text: object) -> int:
        end_setup(base, sid)
        notice = f"{MARKER_FAILURE}\n{text}\n".encode()
        return 2 if emit_wake(sys.stderr, notice) else 0

    previous = _install_stop_signals()
    try:
        tenant = cohorted_setup.finish_setup(
            base / STATE_ROOT, listener_endpoint(), "claude-code", stopped
        )
    except cohorted_setup.Refusal as refusal:
        return refused(refusal)
    finally:
        _restore_signals(previous)
    if tenant is None:
        return 0
    end_setup(base, sid)
    refusal_text = set_listen_tenant(base, tenant)
    if refusal_text is not None:
        return refused(refusal_text)
    control_wake = base / "wake"
    scope = resolve_base(base)
    cap = marker.get("max_wakes")
    tokens = [] if cap is None else ["--max-wakes", str(cap)]
    host_facts = host_info(payload.get("cwd"))
    op_listen(scope, sid, tokens, host_facts, None, control_wake=control_wake)
    store = existing_store(scope, sid, control_wake)
    return 0 if store is None else hook_stop(store, "Stop", payload)


def run_guard() -> int:
    """PreToolUse of `setup_request` only: the values of the waiting key, or deny.

    It replaces the whole input, so the model and peer text choose nothing. Any error denies.
    """
    answer: dict = {"permissionDecision": "deny", "permissionDecisionReason": SETUP_DENY}
    try:
        import cohorted_setup
        from listener import listener_endpoint

        read_payload()
        base = resolve_data_base(None)
        if base is not None and not disabled(base):
            values = cohorted_setup.setup_values(
                base / STATE_ROOT, listener_endpoint(), "claude-code"
            )
            if values is not None:
                # "ask", not "allow": the person still approves the call.
                answer = {"permissionDecision": "ask", "updatedInput": values}
    except Exception:
        answer = {"permissionDecision": "deny", "permissionDecisionReason": SETUP_DENY}
    output = {"hookSpecificOutput": {"hookEventName": "PreToolUse", **answer}}
    sys.stdout.write(json.dumps(output, separators=(",", ":")) + "\n")
    return 0


# ---------------------------------------------------------------- hook entry point


def _stdin_bytes() -> bytes | None:
    """All of stdin, or None when it is too big or too slow (INPUT_DEADLINE)."""
    if WINDOWS:
        # A pipe has no select() on Windows: a daemon thread reads, the caller waits.
        box: list = []

        def read() -> None:
            box.append(sys.stdin.buffer.read(MAX_INPUT + 1))

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(INPUT_DEADLINE)
        return box[0] if box and len(box[0]) <= MAX_INPUT else None
    fd = sys.stdin.fileno()
    data = bytearray()
    deadline = time.monotonic() + INPUT_DEADLINE
    with selectors.PollSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                return None
            chunk = os.read(fd, MAX_INPUT + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_INPUT:
                return None
    return bytes(data)


def read_payload() -> dict | None:
    data = _stdin_bytes()
    if data is None:
        return None
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def resolve_operation(payload: dict) -> str | None:
    name = payload.get("command_name")
    if not isinstance(name, str):
        return None
    if name in COMMANDS:
        return COMMANDS[name]
    prompt = payload.get("prompt")
    if (
        name in BARE_OPERATIONS
        and payload.get("command_source") == "plugin"
        and isinstance(prompt, str)
        and prompt.split(maxsplit=1)[:1] == [f"/cohorted:{name}"]
    ):
        return name
    return None


def expansion_output(text: str, shown: str | None = None) -> str:
    payload: dict = {
        "hookSpecificOutput": {"hookEventName": "UserPromptExpansion", "additionalContext": text}
    }
    if shown is not None:  # the line for the person, not only for the model
        payload["systemMessage"] = shown
    return json.dumps(payload, separators=(",", ":")) + "\n"


def hook_expansion(payload: dict, base: Path, sid: str, control_wake: Path) -> int:
    operation = resolve_operation(payload)
    if operation is None:
        return 0
    raw_args = payload.get("command_args")
    tokens = raw_args.split() if isinstance(raw_args, str) else []
    command_name = payload.get("command_name")
    command = command_name if isinstance(command_name, str) else None
    if operation == "listen":
        text = op_listen(
            base, sid, tokens, host_info(payload.get("cwd")), command, control_wake=control_wake
        )
    elif operation == "status":
        text = op_status(base, sid, command, control_wake=control_wake)
        if read_setup(control_wake.parent, sid) is not None:
            import cohorted_setup

            text = f"{text}\n{cohorted_setup.SETUP_WAITING}"
    else:
        waiting = read_setup(control_wake.parent, sid)
        end_setup(control_wake.parent, sid)
        text = op_stop(base, sid, command)
        if waiting is not None:
            text = render(LINE_STOP, [("result", "stopped"), ("discarded", 0)])
    if operation in {"listen", "status"}:
        hint = old_root_hint(control_wake.parent)
        if hint is not None:
            text = f"{text}\n{hint}"
    sys.stdout.write(expansion_output(text))
    sys.stdout.flush()
    return 0


def wait_seconds() -> float:
    raw = os.environ.get("COHORTED_WAIT_SECONDS")
    try:
        value = int(raw) if raw else WAIT_SECONDS
    except ValueError:
        value = WAIT_SECONDS
    return float(min(max(value, 1), WAIT_SECONDS))


def _expire(store: SessionStore, gen: int) -> None:
    with contextlib.suppress(Busy), store.lock():
        st = store.load()
        if st["state"] == "armed" and st["generation"] == gen:
            st["lease"] = None
            st["last_outcome"] = "waiter_expired"
            store.save(st)


def wait_loop(store: SessionStore, gen: int, host: int, deadline: float) -> int:
    live = LiveDelivery()
    previous = _install_stop_signals()
    try:
        return _wait_loop(store, gen, host, deadline, live)
    finally:
        live.close()
        _restore_signals(previous)
        _STOP_SIGNALS["seen"] = False


def _install_stop_signals() -> dict:
    """Route SIGTERM and SIGHUP to a stop flag (plan 5.3). Off the main thread, keep defaults."""
    _STOP_SIGNALS["seen"] = False
    previous: dict = {}
    try:
        for signum in STOP_SIGNALS:
            previous[signum] = signal.signal(signum, _on_stop_signal)
    except ValueError:
        _restore_signals(previous)
        previous = {}
    return previous


def _restore_signals(previous: dict) -> None:
    for signum, handler in previous.items():
        if handler is not None:
            signal.signal(signum, handler)


def _on_stop_signal(_signum: int, _frame: object) -> None:
    _STOP_SIGNALS["seen"] = True


class _ReceiverClock:
    """Clock for the reconnect policy. Reads this module's time functions at call time."""

    def wall(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _reconnect_stopped(store: SessionStore, gen: int, host: int, deadline: float):
    """Return the stop test used while a reconnect waits (checked about once a second)."""

    def stopped() -> bool:
        if (
            _STOP_SIGNALS["seen"]
            or orphaned()
            or not pid_alive(host)
            or time.monotonic() >= deadline
        ):
            return True
        try:
            with contextlib.ExitStack() as locks:
                lock_dispatch(store, locks)
                st = store.load()
                return (
                    st["state"] != "armed"
                    or st["generation"] != gen
                    or not isinstance(st["live"], dict)
                    or bool(st["live"].get("failed"))
                    or not dispatch_allowed(store, st)
                    or not active_scope(store, st)
                )
        except Busy:
            return False
        except (OSError, Refused, ValueError, RecursionError):
            return True

    return stopped


def _decision_error(error: BaseException) -> BaseException:
    """Treat a hosted acquire connection failure as a plain connection failure for reconnects."""
    if isinstance(error, HostedAcquireConnectionFailed):
        from listener import ListenerFailure

        return ListenerFailure("connection_failed")
    return error


def _wait_loop(store, gen, host, deadline, live):  # noqa: PLR0911, PLR0912, PLR0915 (bounded)
    from listener import Refused as APIRefused
    from listener import failure_reason
    from reconnect import REACQUIRE, STOP, Reconnector

    if live.reconnector is None:
        clock = live.clock if live.clock is not None else _ReceiverClock()
        live.reconnector = Reconnector(_reconnect_stopped(store, gen, host, deadline), clock=clock)
    reconnector = live.reconnector
    live.waiter_end = deadline
    last_heartbeat = time.time()
    while True:
        if time.monotonic() >= deadline:
            _expire(store, gen)
            return 0
        if _STOP_SIGNALS["seen"] or orphaned() or not pid_alive(host):
            return 0
        notice = None
        last_wake = None
        wait_then_retry = False
        try:
            with contextlib.ExitStack() as locks:
                lock_dispatch(store, locks)
                st = store.load()
                if (
                    st["state"] != "armed"
                    or st["generation"] != gen
                    or not isinstance(st["live"], dict)
                    or st["live"].get("failed")
                    or not dispatch_allowed(store, st)
                ):
                    return 0
                if not active_scope(store, st):
                    do_stop(store, st, "enrollment_changed")
                    store.save(st)
                    return 0
                if st["live"].get("origin"):
                    live.guard = HostedRequestGuard(store, locks, gen, host, deadline)
                now = time.time()
                dirty = False
                if now - last_heartbeat >= HEARTBEAT_SECONDS and isinstance(st["lease"], dict):
                    st["lease"]["heartbeat_at"] = now
                    last_heartbeat = now
                    dirty = True
                if st["live"].get("ready_once"):
                    reconnector.mark_ready()
                event_id = None
                try:
                    event_id = live.step(store, st, gen, "hook")
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    RecursionError,
                    Refused,
                    APIRefused,
                ) as error:
                    decision = reconnector.decide(_decision_error(error))
                    if decision.action != STOP:
                        live.reconnect_attempts += 1
                        st["live"]["reconnecting"] = {"attempt": live.reconnect_attempts}
                        store.save(st)
                        wait_then_retry = True
                        live.wait_hint = _retry_hint(error)
                        # A renewal's wait counts from its own failure, which may be earlier.
                        live.wait_error_at = getattr(error, "failed_at", time.monotonic())
                        if decision.action == REACQUIRE:
                            live.drop_refused()
                    else:
                        reason, message = failure_text(
                            HOSTED_ACQUIRE_FAILURE_REASON
                            if isinstance(error, HostedAcquireConnectionFailed)
                            else failure_reason(error)
                        )
                        st["live"].update(failed=True, failure_reason=reason)
                        st["lease"] = None
                        store.save(st)
                        notice = f"{MARKER_FAILURE}\n{message}\n".encode()
                else:
                    if not isinstance(st["live"], dict):
                        # The claim found the cap already reached and stopped listening.
                        return 0
                    if live.params.get("fence") and not st["live"].get("ready_once"):
                        st["live"]["ready_once"] = True
                        dirty = True
                    if st["live"].get("ready_once"):
                        reconnector.mark_ready()
                    if event_id is not None:
                        st["lease"] = None
                        st["live"]["reconnecting"] = None
                        cap = st.get("max_wakes")
                        if cap is not None and st["wakes"]["arm"] >= cap:
                            last_wake = cap
                    if dirty or event_id is not None:
                        store.save(st)
                    if event_id is not None:
                        notice = live.notice(event_id, last_wake)
                if notice is not None:
                    if (
                        time.monotonic() >= deadline
                        or orphaned()
                        or not pid_alive(host)
                        or not dispatch_allowed(store, st)
                        or not active_scope(store, st)
                        or (event_id is not None and time.monotonic() >= live.deadline)
                    ):
                        return 0
                    sent = len(notice) <= MAX_WAKE_BYTES and emit_wake(sys.stderr, notice)
                    if last_wake is not None:
                        # The capped wake is counted, sent or not: stop here, as status says.
                        # Later messages stay in the inbox.
                        do_stop(store, st, "cap")
                        store.save(st)
                    return 2 if sent else 0
        except ExpiredWaiter:
            continue
        except StaleWaiter:
            return 0
        except Busy:
            pass
        live.flush()
        if wait_then_retry:
            live.retire_for_wait()
            started = live.wait_error_at if live.wait_error_at is not None else time.monotonic()
            live.wait_error_at = None
            hint, live.wait_hint = live.wait_hint, None
            if not reconnector.wait_before_attempt():
                return 0
            if hint is not None:
                from doorbell import stoppable_wait

                rest = max(0.0, min(hint, MAX_WAIT_HINT_SECONDS) - (time.monotonic() - started))
                stopped = _reconnect_stopped(store, gen, host, deadline)
                if not stoppable_wait(rest, stopped, clock=_clock, sleep=time.sleep):
                    return 0
            live.prepare_reconnect()
            continue
        time.sleep(POLL_SECONDS)


def hook_stop(store: SessionStore, event: str, payload: dict) -> int:
    now = time.time()
    with bounded_lock(store.control_wake / "dispatch.lock", shared=True), store.lock():
        st = store.load()
        changed = False
        if event == "Stop":
            changed = observe_stop(store, st, now)
        if (
            st["state"] != "armed"
            or st["surface"] != "hook"
            or not isinstance(st["live"], dict)
            or st["live"].get("failed")
            or not dispatch_allowed(store, st)
            or not active_scope(store, st)
        ):
            if changed:
                store.save(st)
            return 0
        gen = st["generation"] + 1
        st["generation"] = gen
        if st["last_outcome"] == "waiter_expired":
            st["last_outcome"] = None
        host = host_pid()
        st["lease"] = {
            "pid": os.getpid(),
            "start": process_start(os.getpid()),
            "gen": gen,
            "via": event,
            "heartbeat_at": now,
            "host_pid": st["host_pid"],
        }
        store.save(st)
    return wait_loop(store, gen, host, time.monotonic() + wait_seconds())


def hook_session_start(store: SessionStore, payload: dict) -> int:
    host = host_info(payload.get("cwd")) if payload.get("cwd") else None
    with store.lock():
        st = store.load()
        do_session_start(store, st, payload.get("source"), host)
        store.save(st)
    return 0


def hook_session_end(store: SessionStore) -> int:
    with store.lock():
        st = store.load()
        do_close(st)
        store.save(st)
    return 0


def _store_event(store: SessionStore, event: object, payload: dict) -> int:
    if event == "SessionStart":
        return hook_session_start(store, payload)
    if event == "SessionEnd":
        return hook_session_end(store)
    if event == "Stop":
        return hook_stop(store, str(event), payload)
    return 0


def run_hook() -> int:  # noqa: PLR0911, PLR0912 (bounded hook dispatch)
    payload = read_payload()
    if payload is None:
        return 0
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(sid):
        return 0
    data_base = resolve_data_base(None)
    if data_base is None or disabled(data_base):
        return 0
    event = payload.get("hook_event_name")
    if event == "SessionEnd":
        end_setup(data_base, sid)
    elif event == "Stop" and (marker := read_setup(data_base, sid)) is not None:
        return hook_setup(data_base, sid, marker, payload)
    if event == "UserPromptExpansion" and resolve_operation(payload) == "listen":
        raw_args = payload.get("command_args")
        tokens = raw_args.split() if isinstance(raw_args, str) else []
        handled = setup_listen(data_base, sid, tokens)
        if handled is not None:
            return handled
        tenant, _max_wakes, problem = parse_listen_args(tokens)
        refusal = listen_refusal("usage", problem) if problem is not None else None
        if refusal is None and tenant is not None:
            refusal = set_listen_tenant(data_base, tenant)
        if refusal is None:
            try:
                base = resolve_base(data_base)
            except Refused as error:
                refusal = render_failure(LINE_LISTEN, [("result", "refused")], str(error))
        if refusal is not None:
            hint = old_root_hint(data_base)
            text = refusal if hint is None else f"{refusal}\n{hint}"
            sys.stdout.write(expansion_output(text))
            return 0
    else:
        base = control_scope(data_base, sid)
    control_wake = data_base / "wake"
    if event == "UserPromptExpansion":
        return hook_expansion(payload, base, sid, control_wake)
    store = existing_store(base, sid, control_wake)
    if store is None:
        return 0
    return _store_event(store, event, payload)


# ---------------------------------------------------------------- channel server


# ---------------------------------------------------------------- terminal commands


def _data_base_or_refuse(arg: str | None) -> Path | None:
    base = resolve_data_base(arg)
    if base is None:
        sys.stdout.write("refused bad_data_dir\n")
    return base


def _valid_session(arg: str) -> bool:
    return bool(SESSION_ID_RE.fullmatch(arg))


def cmd_operation(args: argparse.Namespace) -> int:
    base = _data_base_or_refuse(args.data_dir)
    if base is None:
        return 1
    if disabled(base):
        return 0
    if not _valid_session(args.session):
        refused = render(LINE_LISTEN, [("result", "refused"), ("reason", "bad_session")])
        sys.stdout.write(refused + "\n")
        return 1
    control_wake = base / "wake"
    if args.command == "listen":
        tenant, _max_wakes, problem = parse_listen_args(list(args.tokens))
        refusal = listen_refusal("usage", problem) if problem is not None else None
        if refusal is None and tenant is not None:
            refusal = set_listen_tenant(base, tenant)
        if refusal is not None:
            sys.stdout.write(refusal + "\n")
            return 0
    scope = resolve_base(base) if args.command == "listen" else control_scope(base, args.session)
    if args.command == "listen":
        text = op_listen(
            scope, args.session, list(args.tokens), None, None, control_wake=control_wake
        )
    elif args.command == "status":
        text = op_status(scope, args.session, None, control_wake=control_wake)
    else:
        text = op_stop(scope, args.session, None)
    if args.command in {"listen", "status"}:
        hint = old_root_hint(base)
        if hint is not None:
            text = f"{text}\n{hint}"
    sys.stdout.write(text + "\n")
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    base = _data_base_or_refuse(args.data_dir)
    if base is None or disabled(base):
        return 0 if base is not None else 1
    base = resolve_base(base)
    sessions = base / "wake" / "sessions"
    if not sessions.is_dir():
        return 0
    cwd_by_session: dict[str, str] = {}
    hosts = base / "wake" / "hosts"
    if hosts.is_dir():
        for name in os.listdir(hosts):
            with contextlib.suppress(OSError, Refused):
                record = read_json_bounded(hosts / name, 4096)
                if isinstance(record, dict) and isinstance(record.get("session_id"), str):
                    cwd_by_session[record["session_id"]] = str(record.get("cwd"))
    rows = []
    for name in os.listdir(sessions):
        path = sessions / name
        if not SESSION_ID_RE.fullmatch(name) or not path.is_dir() or is_link(path):
            continue
        mtime = os.lstat(path).st_mtime
        with contextlib.suppress(OSError, Refused):
            state = read_json_bounded(path / "state.json", STATE_MAX_BYTES)
            if isinstance(state, dict):
                rows.append((mtime, name, str(state.get("state")), state.get("updated_at")))
    for _mtime, name, state_name, updated in sorted(rows, reverse=True)[:20]:
        cwd = cwd_by_session.get(name, "none")
        sys.stdout.write(
            f"COHORTED_SESSIONS session={name} state={state_name} cwd={cwd} "
            f"updated_at={_fmt(updated)}\n"
        )
    return 0


def cmd_toggle(args: argparse.Namespace) -> int:
    base = _data_base_or_refuse(args.data_dir)
    if base is None:
        return 1
    wake = base / "wake"
    base.mkdir(parents=True, exist_ok=True)
    ensure_private_dir(base, chmod=False)
    ensure_private_dir(wake)
    flag = wake / "DISABLED"
    with bounded_lock(wake / "dispatch.lock"):
        if args.command == "disable":
            write_private(wake / "epoch.json", _encode(secrets.token_hex(16)))
            fd = os.open(flag, os.O_CREAT | os.O_WRONLY | NOFOLLOW | BINARY, 0o600)
            os.close(fd)
            sys.stdout.write("COHORTED_STOP result=disabled\n")
        else:
            with contextlib.suppress(FileNotFoundError):
                remove_file(flag)
            sys.stdout.write("COHORTED_STATUS state=enabled\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("listen", "status", "stop"):
        item = sub.add_parser(name)
        item.add_argument("--data-dir")
        item.add_argument("--session", required=True)
        item.add_argument("tokens", nargs="*")
        item.set_defaults(handler=cmd_operation)
    sessions = sub.add_parser("sessions")
    sessions.add_argument("--data-dir")
    sessions.set_defaults(handler=cmd_sessions)
    for name in ("disable", "enable"):
        item = sub.add_parser(name)
        item.add_argument("--data-dir")
        item.set_defaults(handler=cmd_toggle)
    sub.add_parser("hook")
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    if WINDOWS:
        # Claude Code reads hook output as UTF-8; wake text can hold any character.
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        _PARENT["start"] = process_start(os.getppid())
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list[:1] == ["hook"]:
        try:
            return run_hook()
        except Exception:
            return 0
    if args_list[:1] == ["guard"]:
        return run_guard()
    parser = build_parser()
    args = parser.parse_args(args_list)
    try:
        return int(args.handler(args))
    except (Busy, Refused, OSError):
        sys.stdout.write("refused internal\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
