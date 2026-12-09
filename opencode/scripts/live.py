"""Foreground Cohorted.ai availability and one locally verified delivery receipt."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import signal
import stat
import sys
import threading
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from . import listener
else:
    import listener

HOST = "cohorted-ai-staging.vercel.app"
ENDPOINT = listener.Endpoint(f"https://{HOST}", HOST, 443, True)
MCP_URL = ENDPOINT.origin + "/mcp"
TENANT = re.compile(f"{listener.UUID}/{listener.UUID}")
REFERENCE = re.compile(r"[A-Za-z0-9_-]{98}==")
GENERATION = re.compile(r"[0-9a-f]{32}")
MAX_RUN_SECONDS = 3600
RECEIPT_SECONDS = 120
WAIT_SECONDS = 5
ACQUIRE_TIMEOUT = 21
REPLAY_TIMEOUT = 12
FETCH_TIMEOUT = 12
RENEW_TIMEOUT = 8
RELEASE_TIMEOUT = 5
RENEW_RESERVE = 5
FENCE_MARGIN = REPLAY_TIMEOUT + RENEW_RESERVE
PIPE_MAX = 2048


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
        with os.fdopen(os.open(directory / "lock", os.O_NOFOLLOW | os.O_RDONLY), "rb") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return False
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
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
    return (phase, active) if phase in {"starting", "ready"} else ("stopped", None)


def lookup(root: Path, tenant: str, *, receipt: bool = False) -> str | dict | None:
    directory, key = enrolled(root, tenant)
    info = key.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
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


def _replay(
    client,
    path: Path,
    state: dict,
    params: dict,
    version: int,
    deadline: float,
    wait: int,
    current,
    *,
    retry_connection: bool = False,
) -> bool:
    free = listener.CAPACITY - len(state["pending"])
    limit = max(1, free)
    query = listener.delivery_params(params, version, limit=limit, waitSeconds=wait)
    if state["cursor"] is not None:
        query["cursor"] = state["cursor"]
    _check_scope(current, deadline)
    reserve = RENEW_RESERVE if wait else 0
    timeout = _bounded_timeout(REPLAY_TIMEOUT, deadline - reserve)
    try:
        page = client.request("ReplayDeliveries", query, timeout=timeout)
    except listener.ListenerFailure as error:
        if retry_connection and error.reason == "connection_failed":
            return False
        raise
    _check_scope(current, deadline)
    if free:
        listener.record_page(path, state, page, limit, version)
    else:
        # Confirm replay before exposing saved pending events without advancing past them.
        if page.get("resetRequired") is not False or not listener.cursor_valid(page.get("cursor")):
            raise listener.ListenerFailure("failed")
        listener.sequences(page.get("events"), limit, version)
    return True


def _handle_delivery(client, path, state, params, version, scope, checkpoint, current, notify):
    pending = state["pending"]
    event = pending[0]
    sequence = int(event["sequence"])
    if sequence > checkpoint:
        deadline = scope["deadline"]
        _check_scope(current, deadline)
        timeout = _bounded_timeout(FETCH_TIMEOUT, deadline - RENEW_RESERVE)
        result = client.request(
            "FetchDelivery",
            listener.delivery_params(params, version, sequence=event["sequence"]),
            timeout=timeout,
        )
        _check_scope(current, deadline)
        available = listener.fetch_available(
            result, event, require_reference=event["kind"] != "canceled"
        )
        if available and not isinstance(result.get("task"), dict):
            raise listener.ListenerFailure("failed")
        _check_scope(current, deadline)
        # Commit a high-water mark before any terminal notice, including across restarts.
        listener.save_state(
            path.parent / "checkpoint.json", {"tenant": state["tenant"], "seq": sequence}
        )
        checkpoint = sequence
        if available and event["kind"] != "canceled":
            _check_scope(current, deadline)
            listener.save_state(
                path.parent / "receipt.json",
                {
                    **scope,
                    "deadline": time.monotonic() + RECEIPT_SECONDS,
                    "reference": result["reference"],
                },
            )
            _check_scope(current, deadline)
            notify("available")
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


def _check_scope(current, deadline: float) -> None:
    if not current():
        raise listener.ListenerFailure("access_denied")
    if time.monotonic() >= deadline:
        raise listener.ListenerFailure("lease_lost")


def _bounded_timeout(timeout: int, deadline: float) -> float:
    remaining = min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        raise listener.ListenerFailure("lease_lost")
    return remaining


def _renew(client, params: dict, old_deadline: float, current):
    _check_scope(current, old_deadline)
    timeout = _bounded_timeout(RENEW_TIMEOUT, old_deadline)
    renew = SimpleNamespace(request=partial(client.request, timeout=timeout))
    result = listener.lease(renew, "RenewListener", params)
    _check_scope(current, old_deadline)
    return result


def run(client, path: Path, state: dict, identity: tuple[int, ...], current, notify) -> None:
    """Run only while the caller owns the canonical tenant lock and enrollment."""
    tenant = state["tenant"]
    active, receipt = (path.parent / name for name in ("active.json", "receipt.json"))
    max_deadline = time.monotonic() + MAX_RUN_SECONDS
    scope = {
        "origin": ENDPOINT.origin,
        "tenant": tenant,
        "generation": secrets.token_hex(16),
        "enrollment": identity,
    }
    highest = _checkpoint(path, tenant)
    params = {"tenant": tenant}
    try:
        receipt.unlink(missing_ok=True)
        if not current():
            raise listener.ListenerFailure("enrollment_required")
        listener.save_state(active, {**scope, "state": "starting", "deadline": max_deadline})
        notify("starting")
        acquire = SimpleNamespace(request=partial(client.request, timeout=ACQUIRE_TIMEOUT))
        fence, deadline, version = listener.lease(acquire, "AcquireListener", params)
        params["fence"] = fence
        startup_deadline = min(deadline, max_deadline)
        _check_scope(current, startup_deadline)
        listener.discard_unsupported(path, state, version)
        _replay(client, path, state, params, version, startup_deadline, 0, current)
        _check_scope(current, startup_deadline)
        scope["deadline"] = startup_deadline
        listener.save_state(active, {**scope, "state": "ready"})
        _check_scope(current, startup_deadline)
        notify("ready")
        replay_can_retry = True
        while time.monotonic() < max_deadline - RENEW_RESERVE:
            _check_scope(current, scope["deadline"])
            if time.monotonic() + FENCE_MARGIN >= deadline:
                _, deadline, version = _renew(client, params, scope["deadline"], current)
                scope["deadline"] = min(deadline, max_deadline)
                _check_scope(current, scope["deadline"])
                listener.discard_unsupported(path, state, version)
                _check_scope(current, scope["deadline"])
                listener.save_state(active, {**scope, "state": "ready"})
            _check_scope(current, scope["deadline"])
            if state["pending"]:
                highest = _handle_delivery(
                    client, path, state, params, version, scope, highest, current, notify
                )
            else:
                replay_can_retry = _replay(
                    client,
                    path,
                    state,
                    params,
                    version,
                    scope["deadline"],
                    WAIT_SECONDS,
                    current,
                    retry_connection=replay_can_retry,
                )
    finally:
        # Fence locally before waiting on the best-effort network release.
        active.unlink(missing_ok=True)
        receipt.unlink(missing_ok=True)
        if "fence" in params:
            with suppress(listener.Refused, OSError, ValueError, TypeError, RecursionError):
                client.request("ReleaseListener", params, timeout=RELEASE_TIMEOUT)


def _interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


def host_run(root: Path, tenant: str, stopped, emit) -> None:
    """Bridge fixed worker phases and exact private receipts to a bound local host."""
    stage = "enrollment"
    try:
        directory, key = enrolled(root, tenant)
        identity = key.lstat()
        credential = listener.load_credential(key)
        client = listener.A2AClient(credential, ENDPOINT)

        def request(method, params, timeout=3):
            nonlocal stage
            if method == "ReplayDeliveries":
                stage = "replay" if params["waitSeconds"] else "initial_replay"
            else:
                stage = {
                    "AcquireListener": "acquire",
                    "RenewListener": "renew",
                    "FetchDelivery": "fetch",
                }.get(method, stage)
            return client.request(method, params, timeout=timeout)

        def current() -> bool:
            return not stopped() and enrollment_current(root, tenant, key, identity)

        def observe(phase: str) -> None:
            if not current():
                return
            receipt = lookup(root, tenant, receipt=True) if phase == "available" else None
            if phase != "available" or receipt is not None:
                emit(phase, receipt)

        with listener.open_state(directory, tenant) as (path, state):
            run(
                SimpleNamespace(request=request),
                path,
                state,
                _identity(identity),
                current,
                observe,
            )
    except (listener.Refused, OSError, ValueError, TypeError, RecursionError) as error:
        if not stopped():
            reason = (
                "lease_busy"
                if isinstance(error, BlockingIOError)
                else listener.failure_reason(error)
            )
            emit("failed", {"stage": stage, "reason": reason})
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
        and os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    ):
        parser.exit(1, "Start listening yourself in an interactive foreground terminal.\n")
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        directory, key = enrolled(args.state_dir, args.tenant)
        identity = key.lstat()
        credential = listener.load_credential(key)
        with listener.open_state(directory, args.tenant) as (path, state):
            run(
                listener.A2AClient(credential, ENDPOINT),
                path,
                state,
                _identity(identity),
                lambda: enrollment_current(args.state_dir, args.tenant, key, identity),
                lambda outcome: print(outcome, flush=True),
            )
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
