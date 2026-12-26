"""Start, inspect, or stop the native Cohorted.ai listener from a Codex skill."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import doorbell
from listener import (
    UUID,
    A2AClient,
    ListenerFailure,
    Refused,
    active_enrollment,
    failure_message,
    failure_reason,
    hosted_enrollment,
    listener_endpoint,
    load_credential,
    read_private,
    save_state,
)
from reconnect import RECONNECTING_STATUS, STOP, Reconnector, SystemClock
from wake import (
    MAX_RETRY_AFTER_SECONDS,
    WAKE_CAP_USAGE,
    Lease,
    NativeQueue,
    Pacer,
    drop_lease,
    finish_lease,
    open_wake_state,
    parse_max_wakes,
    post_notice,
    run_wake,
    wait_for_retry,
)

CODEX = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
# Hosted acquire 21 s, renew, then the first 10 s replay long poll; stop also waits for
# an in-flight acquire plus release. The worker runs until stopped (plan 5.1, no lifetime).
WAIT = 35
RUN_ID = re.compile(r"[0-9a-f]{32}")
STATE_ROOT = Path(".codex") / "cohorted-listener-state"
# Read only by existence checks (plan 3.2): never opened, moved or deleted by the plugin.
OLD_STATE_ROOT = "collective-listener-state"
OLD_ROOT_HINT = (
    "An older listener folder (collective-listener-state) is still on disk. Enroll again under "
    "cohorted-listener-state. Issuing the new key ends the old one at once. Do not use Revoke. "
    "Delete the old folder once you no longer need a rollback."
)
CAP_STOP = "cap"
FAILURE_MARKER = "COHORTED_LISTENER_FAILURE"
FAILURE_GUARD = "Show this explanation only. Call no tools and emit no acknowledgment."
ALREADY_CAP_TEXT = "Already listening. Stop listening first to change --max-wakes."
DEFAULT_MAX_WAKES = 20  # a new listen with no --max-wakes


@contextmanager
def lock(path):
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def running(path):
    try:
        with lock(path):
            return False
    except BlockingIOError:
        return True


def read_record(path):
    try:
        record = json.loads(read_private(path, 1024))
    except FileNotFoundError:
        return {}
    if not isinstance(record, dict):
        raise Refused("Listener ownership state is invalid.")
    return record


def require_binding(directory, record, thread, tenant, origin=None):
    if origin is None and "mode" not in record and record.get("phase") == "ready":
        # An active 0.2.1 worker records its binding separately.
        record = {**read_record(directory / "wake-target.json"), **record}
    run_id = record.get("run")
    binding = {"mode": "native", "thread": thread, "tenant": tenant, "origin": origin}
    if (
        not isinstance(run_id, str)
        or not RUN_ID.fullmatch(run_id)
        or any(record.get(key) != value for key, value in binding.items())
    ):
        raise Refused("Running listener ownership does not match this chat and tenant.")
    return run_id


def wait_until(check):
    deadline = time.monotonic() + WAIT
    while not check() and time.monotonic() < deadline:
        time.sleep(0.1)


def spawn(fd, *arguments):
    """Start this script again as a worker that keeps the owner lock `fd`."""
    env = {key: os.environ[key] for key in ("HOME", "CODEX_HOME") if key in os.environ}
    env["PATH"] = os.defpath
    return subprocess.Popen(  # noqa: S603
        [sys.executable, str(Path(__file__).resolve()), *arguments, "--owner", str(fd)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        pass_fds=(fd,),
    )


def listener_status(record, active, *, repeat=False):
    phase = record.get("phase")
    if phase == "failed":
        return f"Listener failed. {failure_message(record.get('reason'))}"
    if not active or phase == "stopped":
        return "Stopped."
    if phase == "ready":
        if repeat:
            return "Already listening."
        return "Listening: lease and replay confirmed for the selected chat."
    if phase == "starting":
        if repeat:
            return "Already starting."
        return "Listener starting. Check status before sending a test message."
    raise Refused("Running listener status is invalid. Check status before retrying.")


def status_text(record, active, *, repeat=False):
    """Status line, then the plain sentences of plan 5.4 and 5.2 (same wording as Claude Code)."""
    lines = [listener_status(record, active, repeat=repeat)]
    cap = record.get("max_wakes")
    capped = record.get("stop_reason") == CAP_STOP
    if (active and record.get("phase") in ("ready", "starting")) or capped:
        wakes = record.get("wakes", 0)
        if cap is None:
            lines.append(f"Wakes so far: {wakes} (no cap).")
        else:
            lines.append(f"Wakes so far: {wakes} of {cap}.")
    if active and record.get("phase") == "ready" and record.get("reconnecting"):
        lines.append(RECONNECTING_STATUS)
    if capped and not active:
        lines.append(f"Stopped: reached the wake cap ({cap}).")
    return "\n".join(lines)


def terminate(status, owner, run_id):
    """Send one SIGTERM to a worker that ignored its stop record (plan 5.3).

    Only while the worker still holds its owner lock and the record still names this run.
    """
    record = read_record(status)
    pid = record.get("pid")
    if record.get("run") == run_id and type(pid) is int and pid > 0 and running(owner):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)


def old_root_hint(home):
    """Name an older listener folder by existence only; never open, move or delete it (plan 3.2)."""
    if os.path.lexists(home / ".codex" / OLD_STATE_ROOT) and not os.path.lexists(home / STATE_ROOT):
        return OLD_ROOT_HINT
    return None


def listen_until_stopped(
    client, path, state, host, stopped, report, pacer, lease, reconnector, publish
):
    """Run wakes until stopped. A retryable error (plan 5.2) reconnects; a stop error raises.

    After ready, a 409 with Retry-After is waited out once, for at most 300 s (B8-5): another
    listener's long lease then reads as "lease busy" within minutes. A server refusal of the lease
    drops the fence (B8-16). Every wait starts with the channel closed (B8-8). Before ready no
    wait shows Reconnecting, so the status stays "starting".
    """

    def waiting():
        if reconnector.ready:
            publish("ready", reconnecting=True)

    lease.waiting = waiting
    while True:
        try:
            run_wake(client, path, state, host, stopped, report, pacer=pacer, link=lease)
            return
        except (OSError, Refused, ValueError, TypeError, RecursionError) as error:
            started = time.monotonic()
            if (
                isinstance(error, doorbell.LeaseConflict)
                and error.retry_after is not None
                and not lease.link.conflict_waited
                and reconnector.ready
            ):
                lease.close_channel()
                waiting()
                busy = min(error.retry_after, MAX_RETRY_AFTER_SECONDS)
                if not doorbell.stoppable_wait(
                    busy, stopped, clock=time.monotonic, sleep=time.sleep
                ):
                    return
                lease.link.conflict_waited = True
                continue
            if isinstance(error, ListenerFailure) and error.reason == "lease_lost":
                drop_lease(lease)
            if reconnector.decide(error).action == STOP:
                raise
            retry_after = getattr(error, "retry_after", None)
            status = getattr(error, "status", None)
            wait_seconds = None
            if status in (429, 503) and retry_after is not None:
                wait_seconds = min(retry_after, MAX_RETRY_AFTER_SECONDS)  # C26.6
        if not wait_for_retry(lease, stopped, wait_seconds, started, reconnector):
            return
        lease.prepare()


def worker(  # noqa: PLR0915 (bounded worker lifecycle: start, listen, notice, release)
    directory, thread, tenant, run_id, owner, *, origin=None, max_wakes=None
):
    # The inherited open-file description keeps ownership after the launcher exits.
    with os.fdopen(owner, "rb"):
        status = directory / "managed-status.json"
        stop = directory / "managed-stop.json"
        endpoint = None
        state_root = Path.home() / STATE_ROOT
        signalled = {"seen": False}
        live = {"host": None}
        client = None

        def on_signal(_signum, _frame):
            signalled["seen"] = True

        def stopped():
            return (
                signalled["seen"]
                or read_record(stop).get("run") == run_id
                or (endpoint is not None and not active_enrollment(state_root, endpoint, tenant))
            )

        def publish(phase, **fields):
            host = live["host"]
            save_state(
                status,
                {
                    "run": run_id,
                    "phase": phase,
                    "mode": "native",
                    "thread": thread,
                    "tenant": tenant,
                    "pid": os.getpid(),
                    "wakes": host.count if host is not None else 0,
                    "max_wakes": max_wakes,
                    **({"origin": origin} if origin is not None else {}),
                    **fields,
                },
            )

        reconnector = Reconnector(stopped, clock=SystemClock())
        lease = Lease(reconnector)
        pacer = Pacer()

        def report(message):
            if message == NativeQueue.ready_message:
                reconnector.mark_ready()
                publish("ready")
            elif message == "Queue command accepted":
                # Saved events can wake the chat before this run's first replay: ready already.
                reconnector.mark_ready()
                publish("ready")

        previous = {}
        try:
            for signum in (signal.SIGTERM, signal.SIGHUP):
                previous[signum] = signal.signal(signum, on_signal)
            if stopped():
                publish("stopped")
                return
            endpoint = listener_endpoint()
            if origin != (endpoint.origin if endpoint.tls else None):
                raise Refused("Listener start no longer matches its enrolled origin.")
            key = Path.home() / ".codex/cohorted-listener-state/listener.key"
            replay = directory
            if endpoint.tls:
                if (
                    require_binding(directory, read_record(status), thread, tenant, origin)
                    != run_id
                ):
                    raise Refused("Listener start no longer matches its enrolled origin.")
                enrollment, key = hosted_enrollment(state_root, endpoint, tenant)
                replay = enrollment / f"native-{thread}"
            client = A2AClient(load_credential(key), endpoint)
            with open_wake_state(replay, tenant, thread) as (path, state):
                host = NativeQueue(CODEX, thread, tenant, stopped, max_wakes=max_wakes)
                live["host"] = host
                listen_until_stopped(
                    client,
                    path,
                    state,
                    host,
                    stopped,
                    report,
                    pacer,
                    lease,
                    reconnector,
                    publish,
                )
        except (OSError, Refused, ValueError, TypeError, RecursionError) as error:
            host = live["host"]
            if reconnector.ready and not stopped() and not (host is not None and host.queue_failed):
                # Once per failure, only after ready, never for a queue failure or a stop.
                reason = failure_message(failure_reason(error))
                message = f"{FAILURE_MARKER}\n{reason}\n{FAILURE_GUARD}"
                post_notice(CODEX, thread, message)
            publish("failed", reason=failure_reason(error))
        else:
            host = live["host"]
            capped = host is not None and host.capped()
            publish("stopped", stop_reason=CAP_STOP if capped else None)
        finally:
            finish_lease(client, lease)
            for signum, handler in previous.items():
                if handler is not None:
                    signal.signal(signum, handler)


def control(directory, action, thread, tenant, *, origin=None, max_wakes=None):
    owner = directory / "managed-owner.lock"
    status = directory / "managed-status.json"
    stop = directory / "managed-stop.json"
    control_lock = directory / "managed-control.lock"
    with lock(control_lock):
        if action == "start":
            if running(owner):
                record = read_record(status)
                require_binding(directory, record, thread, tenant, origin)
                # A failed run shows its reason; a live one keeps the cap it started with.
                if max_wakes is not None and record.get("phase") in ("starting", "ready"):
                    raise Refused(ALREADY_CAP_TEXT)
                return listener_status(record, active=True, repeat=True)
            max_wakes = max_wakes or DEFAULT_MAX_WAKES
            if not os.access(CODEX, os.X_OK):
                raise Refused("Bundled Codex executable unavailable.")
            run_id = uuid4().hex
            with lock(owner) as fd:
                save_state(
                    status,
                    {
                        "run": run_id,
                        "phase": "starting",
                        "mode": "native",
                        "thread": thread,
                        "tenant": tenant,
                        "wakes": 0,
                        "max_wakes": max_wakes,
                        **({"origin": origin} if origin is not None else {}),
                    },
                )
                child = spawn(
                    fd,
                    "_worker",
                    "--thread",
                    thread,
                    "--tenant",
                    tenant,
                    "--run-id",
                    run_id,
                    *(("--origin", origin) if origin is not None else ()),
                    *(("--max-wakes", str(max_wakes)) if max_wakes is not None else ()),
                )
        elif action == "stop" and running(owner):
            record = read_record(status)
            run_id = require_binding(directory, record, thread, tenant, record.get("origin"))
            save_state(stop, {"run": run_id})
            wait_until(lambda: not running(owner))
            if running(owner):
                terminate(status, owner, run_id)
            return "Stop pending." if running(owner) else "Stopped."
    if action == "start":

        def finished_starting():
            record = read_record(status)
            return (
                record.get("run") != run_id
                or record.get("phase") != "starting"
                or child.poll() is not None
            )

        wait_until(finished_starting)
    with lock(control_lock):
        active = running(owner)
        record = read_record(status)
        phase = record.get("phase")
        if action == "start" and record.get("run") != run_id:
            return "Listener start was superseded. Check status."
        if active or phase == "failed":
            require_binding(directory, record, thread, tenant, record.get("origin"))
        if action == "status":
            return status_text(record, active)
        return listener_status(record, active)


def native_directory(tenant, thread):
    return Path.home() / ".codex" / f"cohorted-native-{tenant.replace('/', '-')}-{thread}"


# guided setup: no saved key yet


def setup_directory(thread):
    return Path.home() / ".codex" / f"cohorted-native-setup-{thread}"


def setup_waiting(thread):
    owner = setup_directory(thread) / "managed-owner.lock"
    return owner.is_file() and running(owner)


def launch_setup(thread, max_wakes):
    """Start the worker that waits for the key mark press, unless one waits already."""
    directory = setup_directory(thread)
    directory.mkdir(mode=0o700, exist_ok=True)
    owner = directory / "managed-owner.lock"
    with lock(directory / "managed-control.lock"):
        if running(owner):
            return
        run_id = uuid4().hex
        save_state(directory / "managed-status.json", {"run": run_id, "phase": "setup"})
        with lock(owner) as fd:
            spawn(
                fd,
                "_setup",
                "--thread",
                thread,
                "--run-id",
                run_id,
                *(("--max-wakes", str(max_wakes)) if max_wakes is not None else ()),
            )


def setup_worker(thread, run_id, owner, *, max_wakes=None):
    """Wait for the person, save the key, then start the usual listener for its tenant."""
    import cohorted_setup

    with os.fdopen(owner, "rb"):
        stop = setup_directory(thread) / "managed-stop.json"
        signalled = {"seen": False}

        def on_signal(_signum, _frame):
            signalled["seen"] = True

        def stopped():
            return signalled["seen"] or read_record(stop).get("run") == run_id

        for signum in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, on_signal)
        try:
            endpoint = listener_endpoint()
            tenant = cohorted_setup.finish_setup(
                Path.home() / STATE_ROOT, endpoint, "codex", stopped
            )
            if tenant is None:
                return
            directory = native_directory(tenant, thread)
            directory.mkdir(mode=0o700, exist_ok=True)
            control(directory, "start", thread, tenant, origin=endpoint.origin, max_wakes=max_wakes)
        except (cohorted_setup.Refusal, Refused) as error:
            post_notice(CODEX, thread, f"{FAILURE_MARKER}\n{error}\n{FAILURE_GUARD}")
        except (OSError, ValueError, TypeError, RecursionError):
            text = "Setup did not finish. Type the listen command again."
            post_notice(CODEX, thread, f"{FAILURE_MARKER}\n{text}\n{FAILURE_GUARD}")


def listen_tenant(thread, tenant, endpoint, max_wakes):
    """The tenant to listen in. None: a setup was started and its lines are printed."""
    import cohorted_setup

    root = Path.home() / STATE_ROOT
    try:
        found = cohorted_setup.usable_tenant(root, endpoint, "codex", tenant)
        if found is None:
            result = cohorted_setup.begin_setup(root, endpoint, "codex")
            if result is None:
                found = tenant
            elif result["state"] == "active":
                found = result["tenant"]
            else:
                launch_setup(thread, max_wakes)
                lines = [*result["lines"], cohorted_setup.SETUP_WAITING]
                if not result["asked"]:
                    lines.append(cohorted_setup.SETUP_VALUES.format(**result["values"]))
                print("\n".join(lines))
                return None
    except cohorted_setup.Refusal as refusal:
        raise Refused(str(refusal)) from None
    if not found:
        raise Refused(
            failure_message("enrollment_required")
            if found is None
            else "Several workspaces are saved. Use the exact workspace/agent UUIDs."
        )
    return found


def setup_control(thread, action):
    """`status` or `stop` while a setup waits."""
    import cohorted_setup

    if action == "status":
        return cohorted_setup.SETUP_WAITING
    directory = setup_directory(thread)
    owner = directory / "managed-owner.lock"
    run_id = read_record(directory / "managed-status.json").get("run")
    save_state(directory / "managed-stop.json", {"run": run_id})
    wait_until(lambda: not running(owner))
    return "Stop pending." if running(owner) else "Stopped."


def only_tenant():
    import cohorted_setup

    saved = cohorted_setup.saved_tenants(Path.home() / STATE_ROOT, listener_endpoint())
    return saved[0] if len(saved) == 1 else None


def main():  # noqa: PLR0912, PLR0915 (fixed CLI routing)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("start", "status", "stop", "_worker", "_setup"))
    parser.add_argument("--thread")
    parser.add_argument("--tenant")
    parser.add_argument("--run-id")
    parser.add_argument("--owner", type=int)
    parser.add_argument("--origin")
    # nargs="?" and append: a missing or repeated value reaches parse_max_wakes and is refused.
    parser.add_argument("--max-wakes", action="append", nargs="?", const="")
    # The cap has one spelling on every host: no "=" form and no abbreviation (plan 5.4).
    if any(word.startswith("--max") and word != "--max-wakes" for word in sys.argv[1:]):
        parser.exit(1, f"{WAKE_CAP_USAGE}\n")
    args = parser.parse_args()
    if args.action not in ("_worker", "_setup"):
        host_thread = os.environ.get("CODEX_THREAD_ID", "")
        if args.thread is None:
            if not re.fullmatch(UUID, host_thread):
                parser.error("Current Codex chat UUID is unavailable or invalid.")
            args.thread = host_thread
        elif re.fullmatch(UUID, host_thread) and args.thread != host_thread:
            parser.error("Requested chat UUID does not match the current Codex chat.")
    if not re.fullmatch(UUID, args.thread or "") or (
        args.tenant is not None and not re.fullmatch(f"{UUID}/{UUID}", args.tenant)
    ):
        parser.error("Use the exact chat UUID and workspace/agent UUIDs.")
    try:
        values = args.max_wakes or []
        if len(values) > 1:
            raise Refused(WAKE_CAP_USAGE)
        max_wakes = parse_max_wakes(values[0] if values else None)
        if values and args.action not in ("start", "_worker", "_setup"):
            parser.error("--max-wakes applies only to start.")
        if args.action == "_setup":
            if args.owner is None or not RUN_ID.fullmatch(args.run_id or ""):
                parser.error("Worker ownership required.")
            setup_worker(args.thread, args.run_id, args.owner, max_wakes=max_wakes)
            return
        tenant = args.tenant
        if args.action in ("status", "stop") and setup_waiting(args.thread):
            directory = native_directory(tenant, args.thread) if tenant else None
            if directory is None or not (
                (directory / "managed-owner.lock").is_file()
                and running(directory / "managed-owner.lock")
            ):
                print(setup_control(args.thread, args.action))
                return
        if args.action == "start":
            endpoint = listener_endpoint()
            if endpoint.tls:
                tenant = listen_tenant(args.thread, tenant, endpoint, max_wakes)
                if tenant is None:
                    return
        elif tenant is None and args.action != "_worker":
            tenant = only_tenant()
        if tenant is None:
            parser.error("Use the exact chat UUID and workspace/agent UUIDs.")
        args.tenant = tenant
        directory = native_directory(args.tenant, args.thread)
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused("State directory must be private and owned by the current user.")
        if args.action == "_worker":
            if args.owner is None or not RUN_ID.fullmatch(args.run_id or ""):
                parser.error("Worker ownership required.")
            worker(
                directory,
                args.thread,
                args.tenant,
                args.run_id,
                args.owner,
                origin=args.origin,
                max_wakes=max_wakes,
            )
        else:
            origin = None
            if args.action == "start":
                endpoint = listener_endpoint()
                if endpoint.tls:
                    hosted_enrollment(Path.home() / STATE_ROOT, endpoint, args.tenant)
                    origin = endpoint.origin
            print(
                control(
                    directory,
                    args.action,
                    args.thread,
                    args.tenant,
                    origin=origin,
                    max_wakes=max_wakes,
                )
            )
            hint = old_root_hint(Path.home()) if args.action in ("start", "status") else None
            if hint is not None:
                print(hint)
    except BlockingIOError:
        parser.exit(1, "Another listener control operation is in progress.\n")
    except Refused as exc:
        parser.exit(1, f"{exc}\n")
    except PermissionError:
        # Codex's workspace sandbox blocks writes under ~/.codex; tell the model to escalate.
        parser.exit(
            1,
            "The controller cannot write its private state under ~/.codex. If this ran inside "
            "the Codex sandbox, ask the user to approve this exact command outside the sandbox "
            "(escalation).\n",
        )
    except (OSError, ValueError, TypeError, RecursionError):
        parser.exit(1, "Listener control failed. Check the private state and credential setup.\n")


if __name__ == "__main__":
    main()
