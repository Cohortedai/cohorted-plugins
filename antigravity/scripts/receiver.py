"""Wait once for Cohorted.ai delivery in an IDE-owned background command."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import random
import re
import signal
import stat
import sys
import time
from contextlib import contextmanager, suppress
from http import HTTPStatus
from pathlib import Path
from uuid import uuid4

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
    failure_message,
    failure_reason,
    fetch_available,
    hosted_enrollment,
    listener_endpoint,
    load_credential,
    open_state,
    read_private,
    record_page,
    save_state,
)
from reconnect import BACKOFF_SECONDS, REACQUIRE, RETRY, STOP, Reconnector, classify

SCHEMA = 4
LEGACY_SCHEMA = 3
LEGACY_NOTICE_LIMIT = 20
COUNT_LIMIT = 1_000_000
MAX_WAKES_LIMIT = 1000
MAX_WAKES_PER_WINDOW = 6
WINDOW_SECONDS = 600
COOLDOWN_SECONDS = 5
PACE_STEP_SECONDS = 1
JOIN_SECONDS = 8.0
SLEEP_JUMP_SECONDS = 30
MAX_GENERATION_RESETS = 3
# Two signal failures in a row that `RenewListener` made good rest the signal call (C24.3).
SIGNAL_FALLBACK_LIMIT = 2
HEARTBEAT_SECONDS = 10.0
HEARTBEAT_REPLY_SECONDS = 5.0
SAFETY_SECONDS = 60.0  # with alerts on, a replay at least about this often (B8-25)
SAFETY_JITTER_SECONDS = 5.0
HOLD_SECONDS = 10  # the 0.4.1 hold of a polling replay
FOLLOW_SLACK_SECONDS = 0.001  # clock residue at a window's end asks for no read of its own
REPLAY_SECONDS = 12  # the time limit of one replay call, as in 0.4.1
LOOPBACK_SECONDS = 3  # 0.4.1 gave every loopback call this long
# With a failed renewal waiting, a replay must end before the lease does: it holds for at most the
# time left less `HOLD_MARGIN_SECONDS`. Under `END_SECONDS` no hold of 1 s fits (C26.1, C26.2).
HOLD_MARGIN_SECONDS = 3
END_SECONDS = HOLD_MARGIN_SECONDS + 1
END_FETCH_SECONDS = 2  # the least lease time a waiting message is still fetched in
ACQUIRE_SPACING_SECONDS = 25  # two acquires in a renewal fault are this far apart (C27.2)
# The server's lease can outlive the local deadline by this, when a release did not reach it.
RELEASE_GAP_SECONDS = 2
MAX_RETRY_AFTER_SECONDS = BACKOFF_SECONDS[-1]  # a server's `Retry-After` is followed to here
CAP_STOP = "cap"
WAKE_CAP_USAGE = "Use --max-wakes with a whole number from 1 to 1000."
RECONNECTING_TEXT = "Reconnecting: listening resumes automatically."
FAILURE_MARKER = "COHORTED_LISTENER_FAILURE"
LAST_WAKE = "COHORTED_LAST_WAKE max_wakes={max_wakes}"
STATE_ROOT = "cohorted-listener-state"
# Read only by existence checks (plan 3.2): never opened, moved or deleted by the plugin.
OLD_STATE_ROOT = "collective-listener-state"
OLD_ROOT_HINT = (
    "An older listener folder (collective-listener-state) is still on disk. Enroll again under "
    "cohorted-listener-state. Issuing the new key ends the old one at once. Do not use Revoke. "
    "Delete the old folder once you no longer need a rollback."
)
TASK = re.compile(rf"{UUID}/task-[0-9]{{1,10}}\Z")
LEGACY_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
REFERENCE = re.compile(r"[A-Za-z0-9_-]{98}==\Z")
DEFAULT_STATE = Path.home() / ".gemini" / STATE_ROOT
DEFAULT_KEY = DEFAULT_STATE / "listener.key"
INVALID_BINDING = "Invalid or obsolete listener binding. Use a fresh private state directory."
PHASES = {"starting", "ready", "reconnecting", "notified", "consumed", "stopped", "failed"}
LEGACY_PHASES = {"starting", "ready", "notified", "consumed", "stopped", "failed"}
COMMON_FIELDS = {
    "schema",
    "run",
    "tenant",
    "conversation",
    "credential",
    "generation",
    "claimed",
    "task",
    "receipt",
    "consumed",
    "count",
    "phase",
    "reason",
}
FIELDS = COMMON_FIELDS | {"max_wakes", "window", "last_dispatch_at"}
LEGACY_FIELDS = COMMON_FIELDS | {"expires"}
# Antigravity hooks (`hooks.json`). A hook never reads peer text: it injects only fixed words,
# UUIDs from the local record, the opaque reference and whole numbers.
HOOK_EVENTS = ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop")
# The server's code mode write tools (`cohorted.code_mode.CODE_MODE_WRITES`, pinned by a test).
HOOK_WRITE_TOOLS = frozenset(
    {
        "task_create",
        "task_claim",
        "task_release",
        "task_submit",
        "task_set_assignees",
        "task_thread_post",
        "task_handover",
        "a2a_send",
        "a2a_reply",
        "a2a_request_input",
        "a2a_resume",
    }
)
HOOK_SERVERS = ("cohorted", "cohorted_cohorted")
HOOK_EAGER_TOOL = re.compile(
    r"mcp_cohorted(?:_cohorted)?_(code_run|a2a_fetch_delivery|setup_request)"
)
HOOK_SETUP_DENY = {"decision": "deny", "reason": "Cohorted.ai: type /listen to start setup."}
HOOK_SETUP_REASON = (
    "Cohorted.ai: ask to set up this computer. Approve it only if you typed /listen."
)
# A guided setup that waits for the person: its run, chat, cap and background task.
SETUP_RECORD = "ide-setup.json"
HOOK_REASON = re.compile(r"[A-Z_]{1,40}")
HOOK_INPUT_LIMIT = 4 * 1024 * 1024
HOOK_LOG_LIMIT = 64 * 1024
HOOK_LIVE_PHASES = ("starting", "ready", "reconnecting")
HOOK_ALLOW = {"decision": "allow"}
HOOK_ASK = {
    "decision": "ask",
    "reason": "Cohorted.ai: this code_run script can write. Approve it only if you asked for "
    "this work.",
}
HOOK_CLAIMED = (
    "Cohorted.ai hook: this delivery is claimed. Do not run receiver.py consume. Fetch it once, "
    "as the inbox skill says."
)
HOOK_STOPPED = (
    "COHORTED_STOPPED run={run}\n"
    "Cohorted.ai hook: listening is stopped in this chat. Do not run receiver.py stop."
)


class Ended(Exception):
    """The run stopped before this publication: user stop, parent exit, signal or enrollment."""


class FailureNotice(Refused):
    """A stop-class failure after the first ready. The fixed marker line is the whole output."""

    def __init__(self, reason):
        super().__init__(f"{FAILURE_MARKER} {failure_message(reason)}")


def private_directory(path):
    if not path.is_absolute():
        raise Refused("Use an absolute private listener state directory.")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refused("Listener directory must be private and owned by you.")


@contextmanager
def lock(path, *, blocking=True):
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused("Listener lock must be private and owned by you.")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def read_record(path):
    try:
        record = json.loads(read_private(path, 4096))
    except FileNotFoundError:
        return {}
    if not isinstance(record, dict):
        raise Refused("Invalid listener control record.")
    return record


def current_conversation():
    value = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    if not re.fullmatch(UUID, value):
        raise Refused("Trusted IDE conversation context is unavailable. Listening was not armed.")
    return value


def current_task(task, conversation):
    return (
        isinstance(task, str)
        and TASK.fullmatch(task) is not None
        and task.partition("/")[0] == conversation
    )


def task_allowed(record, *, cleanup):
    task = record.get("task")
    if task is None or current_task(task, record["conversation"]):
        return True
    return cleanup and isinstance(task, str) and LEGACY_TASK.fullmatch(task) is not None


def valid_common(record, *, cleanup):
    return (
        ("origin" not in record or isinstance(record["origin"], str))
        and isinstance(record.get("run"), str)
        and re.fullmatch(UUID, record["run"]) is not None
        and isinstance(record.get("tenant"), str)
        and re.fullmatch(f"{UUID}/{UUID}", record["tenant"]) is not None
        and isinstance(record.get("conversation"), str)
        and re.fullmatch(UUID, record["conversation"]) is not None
        and isinstance(record.get("credential"), str)
        and Path(record["credential"]).is_absolute()
        and type(record.get("claimed")) is bool
        and type(record.get("consumed")) is bool
        and task_allowed(record, cleanup=cleanup)
        and (
            record.get("receipt") is None
            or (isinstance(record["receipt"], str) and REFERENCE.fullmatch(record["receipt"]))
        )
        and isinstance(record.get("reason"), str)
    )


def valid_time(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def valid_window(record):
    window = record["window"]
    last = record["last_dispatch_at"]
    return (
        isinstance(window, list)
        and len(window) <= MAX_WAKES_PER_WINDOW
        and all(valid_time(stamp) for stamp in window)
        and (last is None or valid_time(last))
    )


def valid_current(record, *, cleanup):
    if set(record) - {"origin"} != FIELDS or record.get("schema") != SCHEMA:
        return False
    cap = record["max_wakes"]
    return (
        valid_common(record, cleanup=cleanup)
        and type(record["generation"]) is int
        and 1 <= record["generation"] <= COUNT_LIMIT
        and type(record["count"]) is int
        and 0 <= record["count"] <= COUNT_LIMIT
        and (
            cap is None
            or (type(cap) is int and 1 <= cap <= MAX_WAKES_LIMIT and record["count"] <= cap)
        )
        and valid_window(record)
        and record["phase"] in PHASES
    )


def valid_legacy(record, *, cleanup):
    if set(record) - {"origin"} != LEGACY_FIELDS or record.get("schema") != LEGACY_SCHEMA:
        return False
    expires = record["expires"]
    return (
        valid_common(record, cleanup=cleanup)
        and type(expires) in (int, float)
        and 0 < expires < float("inf")
        and type(record["generation"]) is int
        and 1 <= record["generation"] <= LEGACY_NOTICE_LIMIT
        and type(record["count"]) is int
        and 0 <= record["count"] <= LEGACY_NOTICE_LIMIT
        and record["phase"] in LEGACY_PHASES
    )


def validate_request(record, *, cleanup=False, legacy=False):
    """Validate the control record. Schema 3 records answer only status and stop (legacy=True)."""
    if record.get("schema") == LEGACY_SCHEMA:
        if not legacy:
            raise Refused("Start a fresh /listen.")
        valid = valid_legacy(record, cleanup=cleanup)
    else:
        valid = valid_current(record, cleanup=cleanup)
    if not valid:
        raise Refused(INVALID_BINDING)
    return record


def active(record):
    if record.get("schema") == LEGACY_SCHEMA and record["expires"] <= time.time():
        return False
    return record["phase"] not in ("stopped", "failed")


def matching(directory, tenant, conversation, run, generation=None, *, cleanup=False, legacy=False):
    record = validate_request(
        read_record(directory / "ide-request.json"), cleanup=cleanup, legacy=legacy
    )
    if (
        record["run"] != run
        or record["tenant"] != tenant
        or record["conversation"] != conversation
        or (generation is not None and record["generation"] != generation)
    ):
        raise Refused("Listener run, generation, tenant, or current chat does not match.")
    return record


def require_active(record):
    if not active(record):
        raise Refused("Listener stopped, failed, or expired. A fresh /listen is required.")


def persist(directory, record, **updates):
    record = {**record, **updates}
    save_state(directory / "ide-request.json", record)
    return record


def cap_reached(record):
    cap = record.get("max_wakes")
    return cap is not None and record["count"] >= cap


def pacing_delay(record, now):
    """Seconds until the next notice may go out: at most 6 in 600 s and 5 s apart (plan 5.1)."""
    delays = [0.0]
    last = record["last_dispatch_at"]
    if last is not None:
        delays.append(max(0.0, last + COOLDOWN_SECONDS - now))
    recent = record["window"][-MAX_WAKES_PER_WINDOW:]
    if len(recent) == MAX_WAKES_PER_WINDOW and now - recent[0] < WINDOW_SECONDS:
        delays.append(recent[0] + WINDOW_SECONDS - now)
    return max(delays)


def notice(record):
    text = (
        f"COHORTED_EVENT workspace={record['tenant'].split('/')[0]} "
        f"reference={record['receipt']} run={record['run']} generation={record['generation']}"
    )
    if cap_reached(record):
        text += "\n" + LAST_WAKE.format(max_wakes=record["max_wakes"])
    return text


def worker_running(directory):
    try:
        with lock(directory / "worker.lock", blocking=False):
            return False
    except BlockingIOError:
        return True


def status_message(record, online):  # noqa: PLR0911 (fixed lifecycle messages)
    if record["phase"] == "stopped":
        return "Stopped. Lease release is best effort; any remaining lease expires shortly."
    if record.get("schema") == LEGACY_SCHEMA and record["expires"] <= time.time():
        return "Expired. A fresh /listen is required."
    if record["phase"] == "failed":
        return "Listener failed. " + failure_message(record["reason"])
    if record["phase"] == "notified":
        return "Delivery completed. Awaiting its exact native task completion."
    if record["phase"] == "consumed":
        return "Delivery claimed. Continue only after its successful exact MCP fetch."
    if record["claimed"] and not online:
        return "Listener worker unavailable. Stop this run before a fresh /listen."
    if record["phase"] == "reconnecting":
        return "Listener paused while it reconnects."
    if record["phase"] == "ready":
        return "Listening: listener lease and initial replay confirmed."
    return "Listener starting. It is not ready for a test delivery yet."


def status_text(record, online):
    """Status line, then the plain sentences of plan 5.4 and 5.2 (as in Claude and Codex)."""
    lines = [status_message(record, online)]
    capped = record["phase"] == "stopped" and record.get("reason") == CAP_STOP
    if active(record) or capped:
        cap = record.get("max_wakes")
        lines.append(
            f"Wakes so far: {record['count']} (no cap)."
            if cap is None
            else f"Wakes so far: {record['count']} of {cap}."
        )
    if record["phase"] == "reconnecting":
        lines.append(RECONNECTING_TEXT)
    if capped:
        lines.append(f"Stopped: reached the wake cap ({record['max_wakes']}).")
    return "\n".join(lines)


def new_request(directory, run, tenant, conversation, credential, endpoint, max_wakes, task=None):
    """Save a fresh listener run. The caller holds the control lock."""
    record = dict(
        schema=SCHEMA,
        run=run,
        tenant=tenant,
        conversation=conversation,
        credential=str(credential),
        generation=1,
        claimed=False,
        task=task,
        receipt=None,
        consumed=False,
        count=0,
        phase="starting",
        reason="",
        max_wakes=max_wakes,
        window=[],
        last_dispatch_at=None,
    )
    if endpoint.tls:
        record["origin"] = endpoint.origin
    save_state(directory / "ide-request.json", record)
    return record


# guided setup: no saved key yet. `start` makes the key, `wait` waits for the person.


def setup_start(directory, endpoint, tenant, conversation, max_wakes):
    """The tenant to listen in, or the dict of a setup that now waits for the person."""
    import cohorted_setup

    try:
        found = cohorted_setup.usable_tenant(directory, endpoint, "antigravity", tenant)
        if found is None:
            result = cohorted_setup.begin_setup(directory, endpoint, "antigravity")
            if result is None:
                found = tenant
            elif result["state"] == "active":
                found = result["tenant"]
            else:
                run = str(uuid4())
                save_state(
                    directory / SETUP_RECORD,
                    {
                        "run": run,
                        "conversation": conversation,
                        "max_wakes": max_wakes,
                        "task": None,
                        "stopped": False,
                    },
                )
                lines = [*result["lines"], cohorted_setup.SETUP_WAITING]
                if not result["asked"]:
                    lines.append(cohorted_setup.SETUP_VALUES.format(**result["values"]))
                return {"setup": lines, "run": run, "generation": 1}
    except cohorted_setup.Refusal as refusal:
        raise Refused(str(refusal)) from None
    if not found:
        raise Refused(
            failure_message("enrollment_required")
            if found is None
            else "Several workspaces are saved. Use the verified workspace/agent tenant UUIDs."
        )
    return found


def setup_record(directory, run, conversation):
    record = read_record(directory / SETUP_RECORD)
    if record.get("run") != run or record.get("conversation") != conversation:
        return None
    return record


def setup_control(directory, action, run, conversation, task):
    """`bind-task`, `status` and `stop` while a setup waits. The caller holds the control lock."""
    import cohorted_setup

    record = setup_record(directory, run, conversation)
    if record is None:
        raise Refused("Listener run, generation, tenant, or current chat does not match.")
    if action == "stop":
        save_state(directory / SETUP_RECORD, {**record, "stopped": True})
        return "Stopped."
    if record["stopped"]:
        raise Refused("Listener stopped, failed, or expired. A fresh /listen is required.")
    if action == "status":
        return cohorted_setup.SETUP_WAITING
    if action == "bind-task" and current_task(task, conversation) and record["task"] is None:
        save_state(directory / SETUP_RECORD, {**record, "task": task})
        return "Native task bound to the current listener generation."
    raise Refused("Require the exact current generation and native background task ID.")


def wait_setup(directory, run, conversation):
    """Wait for the person's key mark press, then make the listener run. The tenant, or None."""
    import cohorted_setup

    endpoint = listener_endpoint()

    def stopped():
        record = setup_record(directory, run, conversation)
        return orphaned() or record is None or record["stopped"]

    with lock(directory / "setup.lock", blocking=False):
        try:
            tenant = cohorted_setup.finish_setup(directory, endpoint, "antigravity", stopped)
        except cohorted_setup.Refusal as refusal:
            with lock(directory / "control.lock"):
                record = setup_record(directory, run, conversation)
                if record:
                    save_state(directory / SETUP_RECORD, {**record, "stopped": True})
            raise Refused(str(refusal)) from None
        if tenant is None:
            return None
        with lock(directory / "control.lock"):
            record = setup_record(directory, run, conversation)
            if record is None or record["stopped"]:
                return None
            _, credential = hosted_enrollment(directory, endpoint, tenant)
            new_request(
                directory,
                run,
                tenant,
                conversation,
                credential,
                endpoint,
                record["max_wakes"],
                record["task"],
            )
    return tenant


def control(  # noqa: PLR0911, PLR0912, PLR0915 (serialized command dispatch)
    directory,
    action,
    tenant,
    run=None,
    generation=None,
    task=None,
    credential=None,
    max_wakes=None,
    conversation=None,
):
    conversation = conversation or current_conversation()
    if tenant is not None and (
        not isinstance(tenant, str) or not re.fullmatch(f"{UUID}/{UUID}", tenant)
    ):
        raise Refused("Use the verified workspace/agent tenant UUIDs.")
    private_directory(directory)
    with lock(directory / "control.lock"):
        if tenant is None and action != "start":
            # A run that began as a setup names no tenant: find it by the run.
            request = read_record(directory / "ide-request.json")
            if request.get("run") != run:
                return setup_control(directory, action, run, conversation, task)
            tenant = request.get("tenant")
        if action == "start":
            previous = read_record(directory / "ide-request.json")
            if previous and active(validate_request(previous, cleanup=True, legacy=True)):
                raise Refused("A listener run is already active. Stop its exact run first.")
            endpoint = listener_endpoint()
            if endpoint.tls:
                found = setup_start(directory, endpoint, tenant, conversation, max_wakes)
                if isinstance(found, dict):
                    return found
                tenant = found
                _, credential = hosted_enrollment(directory, endpoint, tenant, credential)
            elif tenant is None:
                raise Refused("Use the verified workspace/agent tenant UUIDs.")
            else:
                credential = credential or DEFAULT_KEY
            if not credential.is_absolute():
                raise Refused("Use an absolute listener credential path.")
            parent = credential.parent.lstat()
            if (
                not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.getuid()
                or parent.st_mode & 0o077
            ):
                raise Refused("Listener credential parent must be private and owned by you.")
            load_credential(credential)
            record = new_request(
                directory, str(uuid4()), tenant, conversation, credential, endpoint, max_wakes
            )
            return {"run": record["run"], "generation": 1}
        legacy = action in ("status", "stop")
        record = matching(
            directory,
            tenant,
            conversation,
            run,
            generation,
            cleanup=legacy,
            legacy=legacy,
        )
        if action == "stop":
            # A run stopped at its cap says so in status, whichever way it was stopped.
            reason = CAP_STOP if cap_reached(record) else record.get("reason", "")
            persist(directory, record, phase="stopped", reason=reason)
            return "Stop requested. The bounded replay can finish before lease release."
        if action == "status":
            return status_text(record, worker_running(directory))
        require_active(record)
        endpoint = listener_endpoint()
        if record.get("origin") != (endpoint.origin if endpoint.tls else None) or (
            endpoint.tls and not active_enrollment(directory, endpoint, tenant)
        ):
            raise Refused("Listener run no longer matches its enrolled origin.")
        if generation is None or not current_task(task, conversation):
            raise Refused("Require the exact current generation and native background task ID.")
        if action == "bind-task":
            if record["task"] is not None:
                raise Refused("This generation already has a bound native task.")
            persist(directory, record, task=task)
            return "Native task bound to the current listener generation."
        if record["task"] != task:
            raise Refused("Native background task does not match this generation.")
        if action == "consume":
            if record["phase"] != "notified" or not record["receipt"] or record["consumed"]:
                raise Refused("This completion has no unclaimed delivery receipt.")
            record = persist(directory, record, consumed=True, phase="consumed")
            return notice(record)
        if action == "continue":
            if record["phase"] != "consumed" or not record["consumed"]:
                raise Refused("Only an exactly consumed delivery can continue once.")
            if cap_reached(record):
                persist(directory, record, phase="stopped", reason=CAP_STOP)
                return f"Stopped: reached the wake cap ({record['max_wakes']})."
            record = persist(
                directory,
                record,
                generation=record["generation"] + 1,
                claimed=False,
                task=None,
                receipt=None,
                consumed=False,
                phase="starting",
            )
            return {"run": record["run"], "generation": record["generation"]}
        raise Refused("Unknown listener control action.")


def exact_input_task(task, kind):
    expected = "TASK_STATE_INPUT_REQUIRED" if kind == "input_required" else "TASK_STATE_SUBMITTED"
    if not isinstance(task, dict) or not isinstance(task.get("status"), dict):
        return False
    history = task.get("history")
    if (
        task["status"].get("state") != expected
        or not isinstance(history, list)
        or len(history) != 1
    ):
        return False
    message = history[0]
    parts = message.get("parts") if isinstance(message, dict) else None
    return (
        isinstance(parts, list)
        and len(parts) == 1
        and isinstance(parts[0], dict)
        and isinstance(parts[0].get("text"), str)
        and bool(parts[0]["text"])
    )


def _clock():
    """The one clock of the push state, so a test's fake clock reaches it (B8-14, C22.5)."""
    return time.monotonic()


def _sleep(seconds):
    time.sleep(seconds)


class _Lease:
    """The lease and push state of one wait. It is kept across the retries of `deliver` and
    released once, when the wait ends (B8-12, B8-16, B8-20). `params` carries the tenant and,
    while a fence is held, the fence. `link` decides when to renew, open or replay; it makes no
    call itself.
    """

    def __init__(self, path, tenant, reconnector, set_phase):
        self.params = {"tenant": tenant}
        self.reconnector = reconnector
        self.set_phase = set_phase
        self.link = doorbell.PushLink(clock=_clock)
        self.channel = None
        self.fence_path = path.parent / "fence.json"
        self.sink = doorbell.diagnostic_sink(path.parent / "doorbell.log")
        self.saved = doorbell.load_fence(self.fence_path)
        self.generation_resets = 0
        self.waits = 0
        self.anchor = [time.time(), _clock()]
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
        self.follow_until = None  # the end of the follow window after a message (B8-31)
        self.ring_noted = False  # an alert in a window, which no read has covered yet
        self.renewed_at = None  # when the last good renewal came back
        self.called_at = None  # when the last renewal call began (C26.3)
        self.safety_at = None  # when a push-mode safety replay is due (B8-25)
        self.rng = random.Random()  # noqa: S311 (jitter, not security)
        self.plain_only = False  # renew with `RenewListener` until one succeeds (C24.2)
        self.signal_unanswered = False  # the signal call's connection failed; not yet counted
        self.fallbacks = 0  # signal failures in a row that `RenewListener` made good (C24.3)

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

    def close_channel(self):
        """A planned close (B8-8): the socket closes and no back-off starts."""
        channel, self.channel = self.channel, None
        if channel is not None:
            channel.close()
        self.link.channel_closed_cleanly()


class _Attempt:
    """What one attempt of the delivery loop has done with its lease."""

    def __init__(self):
        # A replay page was read since the attempt began or since its last new lease. No channel
        # is opened before it, so a slow open delays no waiting message (C23.2).
        self.read = False
        # That page's messages are done too. Until then a due renewal waits, as long as the
        # lease still covers a whole replay call.
        self.delivered = False


def drop_lease(lease):
    """A server refusal ended the lease (B8-16): close the channel, drop the fence, forget it."""
    lease.close_channel()
    lease.link.drop()
    lease.settled()
    lease.sync()
    doorbell.forget_fence(lease.fence_path)


def release_lease(client, params):
    """Release the listener lease. True when the release reached the server (C20.5): any HTTP
    answer except a lost connection, 429 or 5xx, and a body that cannot be read.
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


def _finish(client, lease):
    """Stop (B8-20): close the channel, release, then forget the fence only after a release that
    reached the server. Runs inside the worker's locks, as before.
    """
    lease.close_channel()
    if lease.link.fence is None:
        return
    if release_lease(client, dict(lease.params)):
        doorbell.forget_fence(lease.fence_path)
        lease.link.drop()
        lease.sync()


def wait_for_retry(lease, stopped, retry_after, started, reconnector):
    """A planned wait before the next attempt or acquire (B8-21). The channel closes first and
    the status shows Reconnecting once ready. Then the back-off runs (when `reconnector` is
    given), then what is left of `retry_after`. False when stop was asked for.
    """
    lease.waits += 1
    if lease.reconnector.ready:
        lease.set_phase("reconnecting")
    lease.close_channel()
    if reconnector is not None and not reconnector.wait_before_attempt():
        return False
    if retry_after is None:
        return True
    left = retry_after - (_clock() - started)
    return doorbell.stoppable_wait(max(0.0, left), stopped, clock=_clock, sleep=_sleep)


def _limits(endpoint):
    """The time limit of a doorbell lease call. Hosted calls keep the doorbell's own 21 s and
    8 s, which are 0.4.1's; on loopback 0.4.1 gave every call 3 s.
    """
    return {} if endpoint.tls else {"seconds": LOOPBACK_SECONDS}


def _renew_limit(endpoint):
    return _limits(endpoint).get("seconds", doorbell.CALL_SECONDS)


def _asked(error):
    """The `Retry-After` of a 429 or 503, at most 300 s, or None (C26.6)."""
    seconds = getattr(error, "retry_after", None)
    if getattr(error, "status", None) not in (429, 503) or not seconds:
        return None
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _confirm_wait(lease, started):
    """The wait `confirm_signal_refusal` uses on a 429 or 503 (B8-4). It never waits: it gives up.

    B8-30: a confirm never waits past the lease. `_shorten` ends the local lease at most 29 s
    after `started`, and the wait to come would use the reconnect schedule, whose longest step is
    300 s (C31.1), so no wait and a renewal after it can ever fit. `Retry-After`, taken as at
    most 300 s, is kept in `asked` for `_gave_up`. The real wait is the hold that follows
    (`_retry_later`, `_poll_held` or `_wait_to_take_again`): no lease call is made in it.
    """

    def wait(retry_after):
        _shorten(lease, started)  # a renewal got no good answer (B8-27)
        if retry_after is not None:
            retry_after = min(retry_after, MAX_RETRY_AFTER_SECONDS)
        wait.asked = retry_after
        return False

    wait.asked = None
    return wait


def _gave_up(retry_after):
    """The error of a confirm that gave up (B8-30): one worth another try, never a lost lease.
    It is treated as a 429: no lease call for `retry_after`, or for the back-off step (R-4).
    """
    error = Refused("Cohorted.ai request failed (HTTP 429).")
    error.status = HTTPStatus.TOO_MANY_REQUESTS
    error.retry_after = retry_after
    return error


def _acquire(client, lease):
    """`CohortedAcquireListener`. The fence is saved to `fence.json`; an OSError is ignored. The
    first renewal comes when 0.4.1 would send it (C24.1).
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
    lease.reconnector.lease_confirmed()
    lease.sync()


def _take_lease(client, lease, state, path, stopped):
    """Get a live lease (plan 2.1). False when stop was asked for.

    With no fence, acquire. With a held fence past its local time, or a fence saved by an earlier
    wait (adopted once), acquire first, with no takeover. A 409 means the lease may still be ours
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
        if left > 0 and not wait_for_retry(lease, stopped, left, _clock(), None):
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
            if not isinstance(error, ListenerFailure) or error.reason != "lease_lost":
                if _poll_held(lease, error, conflict.retry_after, started):
                    return True
                if not lease.confirm_gave_up or classify(error) != RETRY:
                    raise
                return _wait_to_take_again(lease, error, stopped)
        drop_lease(lease)
        raise conflict from None
    discard_unsupported(path, state, INPUT_WAKE_VERSION)  # as 0.4.1, right after the acquire
    return True


def _wait_to_take_again(lease, error, stopped):
    """B8-30: the confirm after a 409 gave up, and there is no held lease to poll. Wait the
    back-off step, never less than `Retry-After`, with the fence kept. None: take the lease
    again. False: stop was asked for.
    """
    step = BACKOFF_SECONDS[min(lease.held_tries, len(BACKOFF_SECONDS) - 1)]
    lease.held_tries += 1
    wait = max(step, _asked(error) or 0)
    if not wait_for_retry(lease, stopped, wait, _clock(), None):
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
    if classify(error) != RETRY or not seconds:
        return False
    # After a confirm that gave up there is no other way on (B8-30). Otherwise only after ready,
    # and only a long push lease.
    if not lease.confirm_gave_up and (
        not lease.reconnector.ready or seconds <= doorbell.PLAIN_LEASE_SECONDS
    ):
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
    """A signal call failed and `RenewListener` then worked: the signal call alone is at fault.
    After two in a row it rests for an hour (C24.3).
    """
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
        wait = _confirm_wait(lease, started)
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
    short. With under 1 s left on a live lease no call is sent (C24.7).
    """
    link = lease.link
    if 0 < link.deadline - _clock() < 1:
        raise ListenerFailure("connection_failed")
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
    lease.reconnector.lease_confirmed()
    return True


def _after_renewal(lease):
    """Channel handling after a renewal (B8-8): no signal closes the channel; a new signal is
    refreshed on the open channel, or the channel reopens when the topic changed.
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


def _margin(state):
    """Renewal margin: 5 s with waiting events, 15 s without (0.4.1)."""
    return 5 if state["pending"] else 15


def _waiting(lease, state):
    """Whether a message waits: one in the state, or more behind a full replay page."""
    return bool(state["pending"]) or lease.full_page


def _renew_turn(client, lease, state, path, stopped, *, retry=False):
    """Renew now, then apply the 0.4.1 time-left rule. False when stop was asked for.

    With `retry`, a failure that `_retry_later` keeps does not end the attempt (B8-24):
    delivery goes on with the lease still held.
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
    if _clock() + _margin(state) >= lease.link.deadline:
        lease.close_channel()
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
        last = link.deadline - _renew_limit(client.endpoint) - 1
        if now + BACKOFF_SECONDS[0] <= last < due:
            due = last
    plain = link.signal is None and link.deadline - now <= doorbell.PLAIN_LEASE_SECONDS - 1
    lease.retry_at = float("inf") if plain else due
    return True


def _held_margin(client, state):
    """B8-28a: how long before the lease ends a held renewal still runs. Room for the next call
    the loop may make (a fetch while a message waits, else a replay) and then for the renewal
    itself, at its own limit. Never later than 0.4.1's rule (C31.2).
    """
    next_call = REQUEST_TIMEOUT if state["pending"] else REPLAY_SECONDS
    return max(_margin(state), next_call + _renew_limit(client.endpoint))


def _renewal_due(client, lease, state):
    """Whether to renew the live lease now.

    A failed renewal waits for its retry time (B8-24). While a message waits, no early,
    scheduled push or retried renewal goes ahead of it (B8-28, C28.1). Such a held renewal runs
    once the lease has room only for the next call and the renewal (B8-28a), and so does any
    renewal while more messages may wait behind a full page, whose next read takes the longest.
    A 30 s lease with only fetches to come keeps 0.4.1's own 5 s rule. None runs within 5 s of
    the last good one. Right after an acquire only the 0.4.1 time-left rule renews (C24.1).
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
        margin = _held_margin(client, state) if held else _margin(state)
        return _clock() >= link.deadline - margin
    if lease.retry_at is not None:
        return True
    if lease.unrenewed:
        return _clock() >= link.deadline - _margin(state)
    return link.renewal_due(_margin(state))


def _end_lease(client, lease, stopped):
    """C26.1: a renewal failed, and the lease no longer covers a replay call.

    When the server answered it (a 5xx with no `Retry-After`, another refusal or a bad body), it
    can be reached: release the lease, so the next turn takes a new one at once. A release that
    did not reach it is followed by a wait past the old lease's end. After a lost connection, a
    timeout or an asked wait, the error ends the attempt, as in 0.4.1 (C27.1). At the end of a
    lease polled after a 409 (C26.3), wait past that end too: the server's lease is over by then.
    False when stop was asked for. Nothing here takes a lease over.
    """
    error = lease.failure
    unanswered = isinstance(error, ListenerFailure) and error.reason == "connection_failed"
    waited = (
        getattr(error, "status", None) == HTTPStatus.TOO_MANY_REQUESTS or _asked(error) is not None
    )
    lease.close_channel()
    if not lease.unconfirmed:
        if unanswered or waited:
            if lease.hold_until is not None:
                # The wait counts from the error, not from now.
                error.retry_after = max(0.0, lease.hold_until - _clock())
            lease.settled()
            raise error
        # A release is a lease call too, so it comes 5 s after the last renewal call (C26.4).
        # No replay fits in what is left of the lease, and 0.4.1 waits 5 s here too. Plan 30.2
        # item 6 would allow this one release sooner; the floor is kept because it spaces calls
        # as 0.4.1 does, and the load gate (G6) failed without it. What it costs, 1.5 s at 0.5 s
        # of network delay, is inside the 4.0 s of 30.2 item 5.
        gap = lease.called_at + doorbell.RENEW_FLOOR_SECONDS - _clock()
        if gap > 0 and not doorbell.stoppable_wait(gap, stopped, clock=_clock, sleep=_sleep):
            return False
        if release_lease(client, dict(lease.params)):
            drop_lease(lease)
            return True
    left = max(0.0, lease.link.deadline + RELEASE_GAP_SECONDS - _clock())
    if not wait_for_retry(lease, stopped, left, _clock(), None):
        return False
    lease.link.expire()
    lease.settled()
    return True


def _fetch_fits(push, state, pace):
    """Whether a message can be fetched now: it waits, pacing lets it go, and the lease still has
    `END_FETCH_SECONDS` for the fetch.
    """
    return (
        bool(state["pending"])
        and push.deadline - _clock() >= END_FETCH_SECONDS
        and (pace is None or pace() <= 0)
    )


def _safety_due(client, lease, state):
    """B8-25: in push mode, whether one replay is due because no other has run for about a
    minute. A due renewal goes first.
    """
    return (
        lease.safety_at is not None
        and _clock() >= lease.safety_at
        and not _renewal_due(client, lease, state)
    )


def _open_channel_if_due(client, lease):
    """Open the doorbell channel when the link says it is due. A failure only starts a back-off."""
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
    lease.link.opened()


def _step(lease, timeout):
    """One channel step. A failed channel is closed and backs off (B8-7); None means it failed."""
    try:
        return lease.channel.step(timeout)
    except ListenerFailure:
        lease.channel = None
        lease.link.socket_failed()
        return None


def _check_wall_jump(lease):
    """Mac sleep (B8-22): a wall-clock step the monotonic clock did not see closes the channel and
    makes the next lease call due at once.
    """
    wall, mono = time.time(), _clock()
    anchor = lease.anchor
    if (wall - anchor[0]) - (mono - anchor[1]) > SLEEP_JUMP_SECONDS:
        lease.close_channel()
        if lease.link.fence is not None:
            lease.link.expire()
            lease.settled()
    anchor[0], anchor[1] = wall, mono


def _replayed(lease, kind, events):
    """A good page of any kind: tell the link, and start the safety timer again (B8-25).

    A push read (`kind` is set) that returned a message opens the follow window, or starts it
    again (B8-31): the ring spacing would hold the alert of a close next message for up to
    10 s, so for that long the host reads as 0.4.1 does. A spaced alert that is already noted
    when a read gives a message, or when a window read ends, was noted before that read began,
    so the read covers it and it is forgotten: it brings no empty read of its own. The same
    holds for an alert noted inside a window (`ring_noted`).
    """
    lease.ring_noted = False
    lease.full_page = events == CAPACITY
    if kind is not None:
        lease.link.replayed(kind, events=events, limit=CAPACITY)
        if events:
            lease.follow_until = _clock() + doorbell.RING_SPACING_SECONDS
    if events or kind == "follow":
        lease.link.rings.forget()
    jitter = lease.rng.uniform(-SAFETY_JITTER_SECONDS, SAFETY_JITTER_SECONDS)
    lease.safety_at = _clock() + SAFETY_SECONDS + jitter


def _window_open(lease):
    return lease.follow_until is not None and _clock() < lease.follow_until


def _covered_by_the_window(lease, events):
    """The channel events for the link. Inside a follow window an alert is not passed on: the
    next window read gives what it announced. Passed on, it would bring an empty read of its
    own once the spacing ends and use the budget that guards against false alerts. It is noted,
    so that a window that ends with no read since still reads once.
    """
    if "ring" not in events or lease.full_page or not _window_open(lease):
        return events
    lease.ring_noted = True
    return [event for event in events if event != "ring"]


def _follow_hold(lease):
    """The hold, in whole seconds, of the window read that may start now; 0 for none (B8-31).

    It is the 0.4.1 hold, cut to the end of the window, to the lease time left less
    `HOLD_MARGIN_SECONDS` (C33.2) and to the time of a renewal retry that is waiting.
    """
    if lease.follow_until is None:
        return 0
    now = _clock()
    hold = min(
        HOLD_SECONDS,
        math.ceil(lease.follow_until - now - FOLLOW_SLACK_SECONDS),
        int(lease.link.deadline - now - HOLD_MARGIN_SECONDS),
    )
    if lease.retry_at is not None and now < lease.retry_at < math.inf:
        hold = min(hold, math.ceil(lease.retry_at - now))
    return max(0, hold)


def _replay(client, lease, state, path, kind, wait):
    """One replay page (B8-10, B8-19). True when a normal page was recorded.

    A generation reset with a cursor is saved, and no page is recorded, at most three times in a
    row (C19.7). Any other reset is refused by `record_page`, as in 0.4.1. With a failed
    renewal waiting, the hold and the call's time limit end before the lease does (C26.2).

    Every read and fetch asks for delivery version 2 (C34.1). The server gives each one what its
    "input needed" setting allows at that moment. A version taken from a lease answer could be
    old: the server leaves newer events out of a page and still moves the cursor past them, so
    such a wake would be lost for good.
    """
    link = lease.link
    limit = REPLAY_SECONDS
    if lease.retries:
        left = link.deadline - _clock()
        wait = max(0, min(wait, int(left - HOLD_MARGIN_SECONDS)))
        limit = wait + 2 if wait else min(REPLAY_SECONDS, left - 1)
    elif kind == "follow":
        limit = wait + 2  # the 0.4.1 margin of a held read; `wait` already ends inside the lease
    lease.replay_started = _clock()
    replay = delivery_params(lease.params, INPUT_WAKE_VERSION, limit=CAPACITY, waitSeconds=wait)
    if state["cursor"] is not None:
        replay["cursor"] = state["cursor"]
    page = client.request("ReplayDeliveries", replay, timeout=limit)
    if _clock() >= link.deadline:
        lease.close_channel()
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
            # With alerts on, what waits after the new cursor may bring no alert: read it now.
            link.request_replay("more")
        return False
    record_page(path, state, page, CAPACITY, INPUT_WAKE_VERSION)
    # record_page refused any reset, so this page is a normal one.
    lease.generation_resets = 0
    _replayed(lease, kind, len(page["events"]))
    return True


def _conflict_wait(error, lease, stopped):
    """B8-5 (C20.1): a 409 with Retry-After is waited out once, and only after ready. True when it
    was waited; the caller then acquires again. Before ready it is not waited (`decide` stops).
    The wait is at most 300 s (plan 31.4), so another listener's long lease cannot keep the
    status at Reconnecting for its whole time: the next 409 goes to `decide`.
    """
    retry_after = getattr(error, "retry_after", None)
    link = lease.link
    if not (
        isinstance(error, doorbell.LeaseConflict)
        and retry_after is not None
        and lease.reconnector.ready
        and not link.conflict_waited
    ):
        return False
    link.conflict_waited = True
    lease.set_phase("reconnecting")
    lease.close_channel()
    # Never under 5 s from the refused acquire: 0.4.1 tries again after 5 s too.
    wait = min(max(retry_after, doorbell.RENEW_FLOOR_SECONDS), MAX_RETRY_AFTER_SECONDS)
    doorbell.stoppable_wait(wait, stopped, clock=_clock, sleep=_sleep)
    return True


def _kept_lease_gone(lease, error, kept):
    """B8-32: whether `error` is the 401 of the first read or fetch on a kept lease. That lease is
    then closed, dropped and forgotten, and the loop takes a new one on its next turn. An error
    of that acquire goes to the caller, as every acquire error does. Nothing is taken over.
    """
    if not kept or error.reason != "lease_lost":
        return False
    drop_lease(lease)
    return True


def run_delivery(  # noqa: PLR0911, PLR0912, PLR0915 (one attempt of the delivery loop)
    client, path, state, stopped, ready, publish, *, pace, lease
):
    """Checkpoint an event before publishing one receipt and completing the native command.

    One attempt of the loop. The lease and its push state belong to `lease` and outlive the
    attempt; `deliver` releases them. A retry keeps a live lease and renews it only when a
    renewal is due (C18.7), after its first replay when the lease still covers one; with no live
    lease it acquires first. `pace` returns the seconds an event must still wait (plan 5.1), and
    pacing is checked before FetchDelivery. A good replay page marks the listen ready.
    """
    if stopped():
        return
    push = lease.link
    attempt = _Attempt()
    lease.full_page = False
    lease.follow_until, lease.ring_noted = None, False
    # A Mac sleep first (B8-22): the monotonic clock stood still, so the lease may only look live.
    _check_wall_jump(lease)
    if lease.failure is not None and push.deadline - _clock() < END_SECONDS:
        push.expire()  # what is left of that lease is too short for a replay
    # B8-32: a lease kept from the attempt before. If the first read or fetch with it says it is
    # gone, it is dropped and taken again at once, in this attempt, once.
    kept = push.lease_live()
    if not kept:
        lease.settled()
        if not _take_lease(client, lease, state, path, stopped):
            return  # stop was asked for
    announced = False
    if state["pending"] and not stopped():
        # Pending events came from an earlier replay of this listen, so the lease is enough
        # to announce ready again after a reconnect or a new generation.
        ready()
        announced = True
    renew_soon = False
    while not stopped():
        _check_wall_jump(lease)
        waits = lease.waits
        attempt.delivered = attempt.delivered or (attempt.read and not _waiting(lease, state))
        if lease.unconfirmed and _clock() >= lease.acquire_at:
            lease.settled()
            push.expire()  # try the acquire again (C26.3)
        # A message that is ready to go, with time for its fetch, goes first, as in 0.4.1.
        if (
            lease.failure is not None
            and push.deadline - _clock() < END_SECONDS
            and not _fetch_fits(push, state, pace)
        ):
            if not _end_lease(client, lease, stopped):
                return
            continue
        if not push.lease_live():
            if not _take_lease(client, lease, state, path, stopped):
                return
            attempt, renew_soon, kept = _Attempt(), False, False
            lease.full_page = False
            lease.follow_until, lease.ring_noted = None, False
        elif _renewal_due(client, lease, state) and (
            attempt.delivered
            or _waiting(lease, state)
            or push.deadline - _clock() <= REPLAY_SECONDS + 1
        ):
            if not _renew_turn(client, lease, state, path, stopped, retry=True):
                return
            renew_soon = False
        if lease.waits != waits:
            announced = False  # R21.3: Reconnecting was shown, the next good replay ends it
        if stopped():
            return
        if lease.channel is not None and push.rings.ignoring:
            lease.close_channel()
        pending = state["pending"]
        if attempt.read and not pending:
            _open_channel_if_due(client, lease)
        if lease.channel is not None:
            # No wait for the channel while a message, a page that was asked for or a window
            # read waits.
            busy = (
                pending
                or lease.full_page
                or push.replay_due() is not None
                or _follow_hold(lease) >= 1
            )
            events = _step(lease, 0.0 if busy else 1.0)
            if events is not None:
                push.steady()
                action = push.events(_covered_by_the_window(lease, events))
                if action:
                    lease.close_channel()
                    renew_soon = action == "renew"
        pushing = lease.channel is not None
        if lease.ring_noted and not _window_open(lease):
            lease.ring_noted = False
            push.request_replay("behind")  # no window read came after that alert: read once
        kind = push.replay_due() if pushing else None
        if pending:
            if pace is not None:
                delay = pace()
                if delay > 0:
                    time.sleep(min(delay, PACE_STEP_SECONDS))
                    continue
            event = pending[0]
            left = push.deadline - _clock()
            if left < 1:
                # Too little lease for a fetch: the message stays pending (B8-29).
                lease.close_channel()
                push.expire()
                raise Refused("Listener lease expired.")
            try:
                result = client.request(
                    "FetchDelivery",
                    delivery_params(lease.params, INPUT_WAKE_VERSION, sequence=event["sequence"]),
                    timeout=min(REQUEST_TIMEOUT, left),
                )
            except ListenerFailure as error:
                if not _kept_lease_gone(lease, error, kept):
                    raise
                continue
            kept = False
            available = fetch_available(result, event, require_reference=True)
            if (
                available
                and event["version"] == INPUT_WAKE_VERSION
                and not exact_input_task(result.get("task"), event["kind"])
            ):
                raise Refused("Invalid input delivery.")
            if stopped():
                return
            if _clock() >= push.deadline:
                lease.close_channel()
                push.expire()
                raise Refused("Listener lease expired.")
            updated = {**state, "pending": pending[1:]}
            # A crash after this checkpoint can drop the wake; never retry that event.
            save_state(path, updated)
            state.update(updated)
            if available and not stopped() and _clock() < push.deadline:
                if not announced:
                    ready()
                    announced = True
                publish(result["reference"])
                return
            continue
        follow = 0
        if pushing and kind is None:
            follow = _follow_hold(lease)
            if follow:
                kind = "follow"
            elif _safety_due(client, lease, state):
                kind = "safety"
            else:
                continue
        if renew_soon and lease.retry_at is None and not lease.full_page:
            # B8-18: renew as soon as the floor allows, with no held replay before it.
            time.sleep(PACE_STEP_SECONDS)
            continue
        # Push mode replays with waitSeconds=0 (B8-19), and so does the first page of an attempt
        # or of a new lease (C23.2), and the page after a full one (B8-28a). The polling body
        # keeps the 0.4.1 hold.
        wait = follow if pushing or not attempt.read or lease.full_page else HOLD_SECONDS
        if lease.retries and push.deadline - _clock() < END_SECONDS:
            continue  # no replay fits: `_end_lease` is next
        if lease.retries or kind == "follow":
            started = lease.replay_started
            since = PACE_STEP_SECONDS if started is None else _clock() - started
            if since < PACE_STEP_SECONDS:
                time.sleep(PACE_STEP_SECONDS - since)  # one replay a second (C26.2, C33.2)
                continue
        try:
            page_read = _replay(client, lease, state, path, kind, wait)
        except ListenerFailure as error:
            if not _kept_lease_gone(lease, error, kept):
                raise
            continue
        kept = False
        if page_read:
            attempt.read = True
            if not lease.unconfirmed:  # a fence only polled is no healthy lease (C26.3)
                lease.reconnector.mark_healthy()
            if not announced and not stopped():
                ready()
                announced = True


def deliver(client, path, state, reconnector, stopped, set_phase, pace, ready, publish):
    """Run delivery until done. The lease survives a retry (C18.6); a retryable error reconnects
    (plan 5.2); a stop error raises. The lease is released once, when this wait ends (B8-20).
    """
    lease = _Lease(path, state["tenant"], reconnector, set_phase)
    try:
        while True:
            try:
                run_delivery(client, path, state, stopped, ready, publish, pace=pace, lease=lease)
                return
            except Exception as error:
                if _conflict_wait(error, lease, stopped):
                    continue
                started = _clock()
                retry_after = getattr(error, "retry_after", None)
                if getattr(error, "status", None) not in (429, 503) or retry_after is None:
                    retry_after = None
                else:
                    retry_after = min(retry_after, MAX_RETRY_AFTER_SECONDS)  # C26.6
                if reconnector.decide(error).action == STOP:
                    raise  # the held fence is released on the way out, as in 0.4.1
                if classify(error) == REACQUIRE:
                    drop_lease(lease)
            if not wait_for_retry(lease, stopped, retry_after, started, reconnector):
                return
    finally:
        _finish(client, lease)


def orphaned():
    """The IDE that started this wait has exited, so the wait was reparented to init (plan 5.3)."""
    return os.getppid() == 1


def finish(directory, run, generation):
    """Mark this run stopped unless it already ended, then return the completion line."""
    with lock(directory / "control.lock"):
        current = read_record(directory / "ide-request.json")
        if (
            current.get("run") == run
            and current.get("generation") == generation
            and current.get("phase") in ("starting", "ready", "reconnecting")
        ):
            persist(
                directory,
                current,
                phase="stopped",
                reason=CAP_STOP if cap_reached(current) else "",
            )
    return f"COHORTED_COMPLETE run={run} generation={generation}"


def wait_once(directory, tenant, run, generation):  # noqa: PLR0915 (single worker ownership scope)
    conversation = current_conversation()
    endpoint = listener_endpoint()
    private_directory(directory)
    with lock(directory / "worker.lock", blocking=False):
        with lock(directory / "control.lock"):
            record = matching(directory, tenant, conversation, run, generation)
            if record.get("origin") != (endpoint.origin if endpoint.tls else None):
                raise Refused("Listener run no longer matches its enrolled origin.")
            require_active(record)
            if record["claimed"] or record["phase"] != "starting":
                raise Refused("This wait generation was already claimed. Start a fresh /listen.")
            persist(directory, record, claimed=True)
        shutdown = False

        def on_signal(_signum, _frame):
            nonlocal shutdown
            shutdown = True

        def stopped():
            if shutdown or orphaned() or not active_enrollment(directory, endpoint, tenant):
                return True
            with lock(directory / "control.lock"):
                current = matching(directory, tenant, conversation, run, generation)
                return not active(current) or cap_reached(current)

        def update(phase, reference=None):
            with lock(directory / "control.lock"):
                current = matching(directory, tenant, conversation, run, generation)
                if (
                    not active(current)
                    or shutdown
                    or orphaned()
                    or not active_enrollment(directory, endpoint, tenant)
                ):
                    raise Ended()
                if reference is None:
                    persist(directory, current, phase=phase)
                    return
                if (
                    not REFERENCE.fullmatch(reference)
                    or current["count"] >= COUNT_LIMIT
                    or cap_reached(current)
                ):
                    raise Refused("Listener reference or notice budget is invalid.")
                now = time.time()
                persist(
                    directory,
                    current,
                    phase=phase,
                    receipt=reference,
                    count=current["count"] + 1,
                    window=[*current["window"], now][-MAX_WAKES_PER_WINDOW:],
                    last_dispatch_at=now,
                )

        def set_phase(phase):
            with lock(directory / "control.lock"):
                current = matching(directory, tenant, conversation, run, generation)
                if active(current):
                    persist(directory, current, phase=phase)

        def pace():
            with lock(directory / "control.lock"):
                current = matching(directory, tenant, conversation, run, generation)
                return pacing_delay(current, time.time())

        def ready():
            update("ready")
            reconnector.mark_ready()

        reconnector = Reconnector(stopped)
        if generation > 1:
            # Only `continue` after a delivered wake reaches a later generation, so this listen
            # was ready. The lease grace starts here: the last wait's release may have failed.
            reconnector.mark_ready()
            reconnector.lease_confirmed()
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        previous = {number: signal.signal(number, on_signal) for number in signals}
        try:
            key = Path(record["credential"])
            tenant_dir = directory / tenant.replace("/", "-")
            if endpoint.tls:
                enrollment, _ = hosted_enrollment(directory, endpoint, tenant, key)
                tenant_dir = enrollment / "replay"
            parent = key.parent.lstat()
            if (
                not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.getuid()
                or parent.st_mode & 0o077
            ):
                raise Refused("Listener credential parent must be private and owned by you.")
            client = A2AClient(load_credential(key), endpoint)
            with open_state(tenant_dir, tenant) as (path, state):
                deliver(
                    client,
                    path,
                    state,
                    reconnector,
                    stopped,
                    set_phase,
                    pace,
                    ready,
                    lambda reference: update("notified", reference),
                )
            return finish(directory, run, generation)
        except Ended:
            return finish(directory, run, generation)
        except (Refused, OSError, ValueError, TypeError) as error:
            if shutdown or orphaned():
                return finish(directory, run, generation)
            reason = failure_reason(error)
            with lock(directory / "control.lock"):
                current = read_record(directory / "ide-request.json")
                owned = current.get("run") == run and current.get("generation") == generation
                live = owned and current.get("phase") not in ("stopped", "notified", "consumed")
                if live:
                    persist(directory, current, phase="failed", reason=reason)
            if live and reconnector.ready:
                raise FailureNotice(reason) from None
            raise Refused("Listener wait failed. Use /status for the fixed diagnostic.") from None
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler if handler is not None else signal.SIG_DFL)


def old_root_hint(home):
    """Name an older listener folder by existence only; never open, move or delete it (plan 3.2)."""
    gemini = home / ".gemini"
    if os.path.lexists(gemini / OLD_STATE_ROOT) and not os.path.lexists(gemini / STATE_ROOT):
        return OLD_ROOT_HINT
    return None


def parse_max_wakes(values, action):
    """Validate `--max-wakes` before anything starts (plan 5.4). Values come from argparse."""
    if values is None:
        return None
    if action != "start":
        raise Refused("--max-wakes applies only to start.")
    if (
        len(values) != 1
        or not re.fullmatch(r"[1-9][0-9]{0,3}", values[0])
        or int(values[0]) > MAX_WAKES_LIMIT
    ):
        raise Refused(WAKE_CAP_USAGE)
    return int(values[0])


def hook_record(directory, conversation=None):
    """The listener record, or None when there is none or it belongs to another chat."""
    record = read_record(directory / "ide-request.json")
    if not record:
        return None
    validate_request(record, cleanup=True, legacy=True)
    if conversation is not None and record["conversation"] != conversation:
        return None
    return record


def cohorted_call(tool_call):
    """(tool name, arguments) of a Cohorted.ai MCP call, lazy or eager (review D5), or None."""
    if not isinstance(tool_call, dict):
        return None
    name, args = tool_call.get("name"), tool_call.get("args")
    if name == "call_mcp_tool":
        if isinstance(args, dict) and args.get("ServerName") in HOOK_SERVERS:
            return args.get("ToolName"), args.get("Arguments")
        return None
    eager = HOOK_EAGER_TOOL.fullmatch(name) if isinstance(name, str) else None
    return (eager[1], args) if eager else None


def hook_claim(directory, conversation, record):
    """Claim this chat's waiting delivery once (atomic in `control`), or None."""
    if not (
        active(record)
        and record["phase"] == "notified"
        and record["receipt"]
        and not record["consumed"]
        and record["task"] is not None
        # The old `wait` holds `worker.lock` until it exits; a successor `wait` before then fails.
        and not worker_running(directory)
    ):
        return None
    try:
        text = control(
            directory,
            "consume",
            record["tenant"],
            record["run"],
            record["generation"],
            record["task"],
            conversation=conversation,
        )
    except Refused:
        return None  # a lost claim: the model runs `consume` as before
    return f"{text}\n{HOOK_CLAIMED}"


def hook_session_start(directory):
    """Clear a dead run: claimed, live phase, and no worker holds `worker.lock`."""

    def dead(record):
        return (
            record is not None
            and active(record)
            and record["claimed"]
            and record["phase"] in HOOK_LIVE_PHASES
        )

    if not dead(hook_record(directory)):
        return {}, "none"
    with lock(directory / "control.lock"):
        record = hook_record(directory)
        if not dead(record) or worker_running(directory):
            return {}, "none"
        persist(directory, record, phase="stopped", reason=CAP_STOP if cap_reached(record) else "")
    return {}, "reaped"


def hook_pre_invocation(directory, conversation, payload):
    record = hook_record(directory, conversation)
    typed = payload.get("lastUserInput")
    if isinstance(typed, str) and typed.strip() == "/stop":
        setup = read_record(directory / SETUP_RECORD)
        if setup.get("conversation") == conversation and not setup.get("stopped"):
            save_state(directory / SETUP_RECORD, {**setup, "stopped": True})
    if record is None:
        return {}, "none"
    if isinstance(typed, str) and typed.strip() == "/stop" and active(record):
        control(directory, "stop", record["tenant"], record["run"], conversation=conversation)
        text, word = HOOK_STOPPED.format(run=record["run"]), "stopped"
    else:
        text, word = hook_claim(directory, conversation, record), "claimed"
    if text is None:
        return {}, "none"
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}, word


def hook_setup_request(payload):
    """`setup_request` gets the values of the waiting key and no others. Any error denies."""
    try:
        import cohorted_setup

        values = cohorted_setup.setup_values(DEFAULT_STATE, listener_endpoint(), "antigravity")
        if values is None:
            return HOOK_SETUP_DENY, "deny-setup"
        tool = payload["toolCall"]
        if tool.get("name") == "call_mcp_tool":
            # `overwrite` merges at the top level only, so the whole `Arguments` is replaced.
            was_text = isinstance(tool["args"].get("Arguments"), str)
            values = {"Arguments": json.dumps(values) if was_text else values}
        answer = {"decision": "ask", "reason": HOOK_SETUP_REASON, "overwrite": values}
        return answer, "ask-setup"
    except Exception:
        return HOOK_SETUP_DENY, "deny-setup"


def hook_pre_tool(payload):
    """Rule R1: ask before a `code_run` script that can write (review D4: `ask`)."""
    call = cohorted_call(payload.get("toolCall"))
    if call is not None and call[0] == "setup_request":
        return hook_setup_request(payload)
    if call is None or call[0] != "code_run":
        return HOOK_ALLOW, "allow"
    try:
        arguments = call[1]
        if isinstance(arguments, str):  # the docs do not say if `Arguments` is an object or text
            arguments = json.loads(arguments)
        code = arguments["code"]
        writes = not isinstance(code, str) or any(name in code for name in HOOK_WRITE_TOOLS)
    except (LookupError, TypeError, ValueError, RecursionError):
        writes = True
    return (HOOK_ASK, "ask-code-run") if writes else (HOOK_ALLOW, "allow")


def hook_post_tool(directory, conversation, payload):
    """A failed wake fetch ends the run, as the inbox skill says."""
    call = cohorted_call(payload.get("toolCall"))
    if call is None or call[0] != "a2a_fetch_delivery" or not payload.get("error"):
        return {}, "none"
    record = hook_record(directory, conversation)
    if record is None or record["phase"] != "consumed":
        return {}, "none"
    control(directory, "stop", record["tenant"], record["run"], conversation=conversation)
    return {}, "fetch-failed"


def hook_stop(directory, conversation, payload):
    """Catch a delivery that arrived in the turn's last model call: continue once."""
    if (
        payload.get("terminationReason") != "NO_TOOL_CALL"
        or payload.get("continuationActive") is not False
        or payload.get("executionNum") != 0
        or payload.get("error")
    ):
        return {}, "none"
    record = hook_record(directory, conversation)
    text = record and hook_claim(directory, conversation, record)
    if not text:
        return {}, "none"
    return {"decision": "continue", "reason": text}, "continue"


def hook_log(directory, line):
    """One line per hook run: time, event, result word. No IDs and no user text (plan 3.6)."""
    path = directory / "hooks.log"
    try:
        size = path.lstat().st_size
    except FileNotFoundError:
        size = 0
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    if size > HOOK_LOG_LIMIT:
        flags |= os.O_TRUNC
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8") as stream:
        stream.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")


def run_hook(argv):
    """Answer one Antigravity hook. Fails open: on any error, the default answer (review D9)."""
    event = argv[0] if len(argv) == 1 and argv[0] in HOOK_EVENTS else None
    default = HOOK_ALLOW if event == "PreToolUse" else {}
    answer, word, directory, payload = default, "none", None, {}
    try:
        # Hooks never create the state folder: it exists only after the first /listen.
        directory = DEFAULT_STATE if DEFAULT_STATE.is_dir() else None
        data = sys.stdin.buffer.read(HOOK_INPUT_LIMIT + 1)
        guarded = event == "PreToolUse" and b"setup_request" in data
        default = answer = HOOK_SETUP_DENY if guarded else default  # any error on it denies
        if len(data) > HOOK_INPUT_LIMIT:
            raise ValueError("hook input too large")
        payload = json.loads(data)
        if not isinstance(payload, dict):
            raise ValueError("hook input is not an object")
        conversation = payload.get("conversationId")
        if not isinstance(conversation, str) or not re.fullmatch(UUID, conversation):
            conversation = None
        chat = directory is not None and conversation is not None
        if event == "PreToolUse":
            answer, word = hook_pre_tool(payload)
        elif event == "SessionStart" and directory is not None:
            answer, word = hook_session_start(directory)
        elif event == "PreInvocation" and chat:
            answer, word = hook_pre_invocation(directory, conversation, payload)
        elif event == "PostToolUse" and chat:
            answer, word = hook_post_tool(directory, conversation, payload)
        elif event == "Stop" and chat:
            answer, word = hook_stop(directory, conversation, payload)
    except Refused:
        answer, word = default, "none"
    except Exception:
        answer, word = default, "error"
    print(json.dumps(answer), flush=True)
    if directory is not None and event is not None:
        line = f"{event} {word}"
        reason = payload.get("terminationReason") if isinstance(payload, dict) else None
        if event == "Stop" and isinstance(reason, str) and HOOK_REASON.fullmatch(reason):
            line += f" reason={reason}"
        with suppress(OSError):
            hook_log(directory, line)
    return 0


def main():  # noqa: PLR0912 (fixed CLI routing)
    if sys.argv[1:2] == ["hook"]:
        return run_hook(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "action", choices=("start", "bind-task", "wait", "consume", "continue", "status", "stop")
    )
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--tenant")
    parser.add_argument("--run")
    parser.add_argument("--generation", type=int)
    parser.add_argument("--task")
    parser.add_argument("--credential-file", type=Path)
    parser.add_argument("--max-wakes", action="append", nargs="?", const="")
    # The cap has one spelling on every host: no "=" form and no abbreviation (plan 5.4).
    if any(word.startswith("--max") and word != "--max-wakes" for word in sys.argv[1:]):
        print(WAKE_CAP_USAGE, flush=True)
        return 1
    args = parser.parse_args()
    try:
        max_wakes = parse_max_wakes(args.max_wakes, args.action)
        if args.action == "wait":
            if args.generation is None:
                raise Refused("Wait requires the exact generation.")
            tenant = args.tenant
            if tenant is None:
                conversation = current_conversation()
                request = read_record(args.state_dir / "ide-request.json")
                if request.get("run") == args.run:
                    tenant = request.get("tenant")
                elif setup_record(args.state_dir, args.run, conversation) is not None:
                    tenant = wait_setup(args.state_dir, args.run, conversation)
                    if tenant is None:
                        print("Stopped.", flush=True)
                        return 0
                else:
                    raise Refused("Listener run, generation, tenant, or current chat mismatch.")
            result = wait_once(args.state_dir, tenant, args.run, args.generation)
        else:
            result = control(
                args.state_dir,
                args.action,
                args.tenant,
                args.run,
                args.generation,
                args.task,
                args.credential_file,
                max_wakes=max_wakes,
            )
        if isinstance(result, dict) and "setup" in result:
            print("\n".join(result.pop("setup")), flush=True)
        print(json.dumps(result) if isinstance(result, dict) else result, flush=True)
        if args.action in ("start", "status"):
            hint = old_root_hint(Path.home())
            if hint is not None:
                print(hint, flush=True)
    except Refused as error:
        print(str(error), flush=True)
        return 1
    except (OSError, ValueError, TypeError):
        print("Listener unavailable. Check current host context, exact run, and private setup.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
