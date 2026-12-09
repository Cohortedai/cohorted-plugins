"""One-shot listener for a Cursor-owned monitored Shell command."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import signal
import stat
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from listener import (
    CAPACITY,
    UUID,
    A2AClient,
    Refused,
    active_enrollment,
    delivery_params,
    discard_unsupported,
    failure_message,
    failure_reason,
    fetch_available,
    hosted_enrollment,
    lease,
    listener_endpoint,
    load_credential,
    open_state,
    read_private,
    record_page,
    save_state,
)

STATE = Path.home() / ".cursor" / "collective-listener-state"
SCRIPT = Path(__file__).resolve()
MARKER = "COHORTED_CURSOR_WAKE"
REASON = "Cohorted.ai wake notice"
LIFETIME = 900
CONTROL_TTL = 120
TOOL_TTL = 30
RECEIPT_TTL = 45
DISPATCH_TTL = 20
MAX_HOOK_BYTES = 262_144
ACTIVE = {"pending", "listening", "receipt-ready", "claimed"}
CONTROLS = {"listen-cursor": "start", "status-cursor": "status", "stop-cursor": "stop"}
REFERENCE = re.compile(r"[A-Za-z0-9_-]{98}==")
TICKET = re.compile(r"[A-Za-z0-9_-]{32}")
SERVER_NAMES = {"cohorted-cursor", "plugin-cohorted-cursor-cohorted-cursor"}
LEGACY_SERVER_NAMES = {"collective-cursor", "plugin-agents-collective-cursor-collective-cursor"}
FETCH = "a2a_fetch_delivery"
# shortcut: exact dispatch is exercised offline; enable only after native allow/deny and opt-in.
AUTO_FETCH_VERIFIED = False
DENY = {"permission": "deny", "agent_message": "Cohorted.ai authorization is unavailable."}
ERRORS = (Refused, OSError, ValueError, TypeError, KeyError, RecursionError)


def private_root(root):
    parent = root.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid():
        raise Refused("Listener state parent must be owned by the current user.")
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refused("Listener state must be private and owned by the current user.")


@contextmanager
def lock(path, *, blocking=True):
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused("Listener lock must be private and owned by the current user.")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def record(path):
    try:
        value = json.loads(read_private(path, 4096))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise Refused("Invalid Cursor listener record.")
    return value


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def chat_path(root, chat):
    return root / f"chat-{chat}.json"


def run_path(root, run):
    return root / f"run-{run}.json"


def worker_path(root, run):
    return root / f"worker-{run}.lock"


def live_worker(root, run):
    try:
        with lock(worker_path(root, run), blocking=False):
            return False
    except BlockingIOError:
        return True


def current_run(root, chat):
    run = record(chat_path(root, chat)).get("run")
    return record(run_path(root, run)) if isinstance(run, str) and re.fullmatch(UUID, run) else {}


def update_run(root, run, **changes):
    updated = {**run, **changes}
    save_state(run_path(root, run["run"]), updated)
    return updated


def terminal(root, run, phase, reason=""):
    return update_run(root, run, phase=phase, receipt=None, ticket=None, reason=reason)


def active(run):
    phase = run.get("phase")
    if phase not in ACTIVE or (phase == "claimed" and run.get("receipt") is None):
        return False
    now = time.time()
    return run["expires"] > now and (
        phase not in {"receipt-ready", "claimed"} or run["receipt_expires"] > now
    )


def context(payload, *, tool=False):
    names = (
        ("conversation_id", "generation_id", "tool_use_id")
        if tool
        else ("conversation_id", "generation_id")
    )
    if any(
        not isinstance(payload.get(name), str)
        or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", payload[name])
        for name in names
    ):
        raise Refused("Cursor chat, turn, or invocation context is unavailable.")
    return [digest(payload[name]) for name in names]


def command(args):
    return shlex.join(["python3", str(SCRIPT), *args])


def parse_command(text):
    if not isinstance(text, str):
        return None
    prefix = command([]) + " "
    if not text.startswith(prefix):
        return None
    args = shlex.split(text.removeprefix(prefix))
    if command(args) != text:
        raise Refused("Expected an exact receiver command.")
    return args


def invocation(args):
    match args:
        case ["start", tenant, nonce] if re.fullmatch(f"{UUID}/{UUID}", tenant) and re.fullmatch(
            UUID, nonce
        ):
            return tenant, nonce
        case ["status" | "stop" | "worker", nonce] if re.fullmatch(UUID, nonce):
            return nonce, nonce
        case ["claim", run, ticket, nonce] if re.fullmatch(UUID, run) and TICKET.fullmatch(
            ticket
        ) and re.fullmatch(UUID, nonce):
            return run, nonce
        case _:
            raise Refused("Invalid Cursor listener command.")


def marker_pattern(run):
    return rf"^{MARKER} {run} [A-Za-z0-9_-]{{32}}\r?$"


def submit(root, payload):
    prompt = payload.get("prompt")
    action = CONTROLS.get(prompt.strip()) if isinstance(prompt, str) else None
    if action is None or payload.get("attachments"):
        return
    chat, generation = context(payload)
    path = chat_path(root, chat)
    previous = record(path)
    if previous.get("generation") == generation:
        return
    run = current_run(root, chat)
    if action == "stop" and run and run["phase"] in ACTIVE:
        terminal(root, run, "stopped")
    save_state(
        path,
        {
            **previous,
            "action": action,
            "generation": generation,
            "permit_expires": time.time() + CONTROL_TTL,
        },
    )


def allowed(root, args, scope):
    target, _ = invocation(args)
    chat_id, generation = scope[:2]
    if args[0] in ("start", "status", "stop"):
        chat = record(chat_path(root, chat_id))
        return (
            chat.get("action") == args[0]
            and chat.get("generation") == generation
            and time.time() < chat["permit_expires"]
        )
    run = current_run(root, chat_id)
    if run.get("run") != target or not active(run):
        return False
    if args[0] == "worker":
        return run["phase"] == "pending" and not run["started"] and run["generation"] == generation
    return run["phase"] == "receipt-ready" and time.time() < run["receipt_expires"]


def permit_path(root, args):
    _, nonce = invocation(args)
    return root / f"permit-{args[0]}-{nonce}.json"


def shell_hook(root, event, payload, source, args):
    before = event == "preToolUse"
    scope = context(payload, tool=True)
    target, _ = invocation(args)
    with lock(root / "control.lock"):
        if not allowed(root, args, scope):
            return DENY
        path = permit_path(root, args)
        permit = record(path)
        previous_live = permit.get("expires", 0) > time.time()
        if before:
            if payload.get("tool_name") not in ("Shell", "shell") or previous_live:
                return DENY
            if args[0] == "worker" and (
                type(source.get("block_until_ms")) is not int
                or source["block_until_ms"] != 0
                or source.get("notify_on_output")
                != {"pattern": marker_pattern(target), "reason": REASON}
            ):
                return DENY
            save_state(
                path,
                {
                    "command": digest(command(args)),
                    "scope": scope,
                    "expires": time.time() + TOOL_TTL,
                    "ready": False,
                },
            )
        else:
            if (
                not previous_live
                or permit.get("ready")
                or permit.get("scope") != scope
                or permit.get("command") != digest(command(args))
            ):
                return DENY
            save_state(path, {**permit, "ready": True})
    return {}


def consume_permit(root, args):
    path = permit_path(root, args)
    permit = record(path)
    scope = permit.get("scope")
    if (
        not permit.get("ready")
        or time.time() >= permit["expires"]
        or permit.get("command") != digest(command(args))
        or not allowed(root, args, scope)
    ):
        raise Refused("A matching native Cursor invocation is required.")
    path.unlink()
    return scope


def endpoint_for(run):
    endpoint = listener_endpoint()
    if not endpoint.tls or endpoint.origin != run["origin"]:
        raise Refused("Listener origin changed.")
    return endpoint


def start(root, chat, generation, tenant):
    previous = current_run(root, chat)
    if active(previous):
        raise Refused("This chat already has a listener. Stop it before starting another.")
    endpoint = listener_endpoint()
    if not endpoint.tls or not active_enrollment(root, endpoint, tenant):
        return {"phase": "failed", "message": failure_message("enrollment_required")}
    run = str(uuid4())
    save_state(
        run_path(root, run),
        {
            "run": run,
            "chat": chat,
            "generation": generation,
            "tenant": tenant,
            "origin": endpoint.origin,
            "phase": "pending",
            "expires": time.time() + LIFETIME,
            "started": False,
        },
    )
    path = chat_path(root, chat)
    save_state(path, {**record(path), "run": run})
    return {
        "phase": "pending",
        "command": command(["worker", run]),
        "notify_on_output": {"pattern": marker_pattern(run), "reason": REASON},
    }


def claim(root, run, generation, ticket):
    if (
        not live_worker(root, run["run"])
        or not hmac.compare_digest(digest(ticket), run["ticket"])
        or not active_enrollment(root, endpoint_for(run), run["tenant"])
    ):
        raise Refused("No available delivery for this invocation.")
    receipt = run["receipt"]
    if not REFERENCE.fullmatch(receipt):
        raise Refused("Invalid delivery reference.")
    if not AUTO_FETCH_VERIFIED:
        terminal(root, run, "claimed")
        return {"phase": "claimed", "available": True}
    update_run(
        root,
        run,
        phase="claimed",
        ticket=None,
        claim_generation=generation,
        receipt_expires=min(run["receipt_expires"], time.time() + DISPATCH_TTL),
    )
    return {"phase": "claimed", "tenant": run["tenant"], "reference": receipt}


def status(root, run):
    phase = run.get("phase", "idle")
    if phase in ACTIVE and (phase != "claimed" or run.get("receipt")) and not active(run):
        phase = terminal(root, run, "expired")["phase"]
    if (
        phase in {"pending", "listening", "receipt-ready"}
        and run["started"]
        and not live_worker(root, run["run"])
    ):
        phase = terminal(root, run, "failed", "failed")["phase"]
    return {
        "phase": phase,
        **({"message": failure_message(run.get("reason"))} if phase == "failed" else {}),
    }


def execute(root, args):
    with lock(root / "control.lock"):
        chat, generation, _ = consume_permit(root, args)
        action = args[0]
        if action in ("start", "status", "stop"):
            path = chat_path(root, chat)
            save_state(path, {**record(path), "action": None})
        if action == "start":
            return start(root, chat, generation, args[1])
        run = current_run(root, chat)
        if action == "claim":
            return claim(root, run, generation, args[2])
        return status(root, run)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Refused("Duplicate JSON fields.")
    return result


def guarded_tool(payload):
    server, tool = payload.get("mcp_server_name"), payload.get("tool_name")
    return (
        isinstance(server, str)
        and (server in SERVER_NAMES or server in LEGACY_SERVER_NAMES)
        and tool == FETCH
    )


def dispatch(root, payload):
    if not guarded_tool(payload):
        return {}
    if not AUTO_FETCH_VERIFIED or payload["mcp_server_name"] in LEGACY_SERVER_NAMES:
        return DENY
    chat, generation, _ = context(payload, tool=True)
    arguments = json.loads(payload["tool_input"], object_pairs_hook=unique_object)
    with lock(root / "control.lock"):
        run = current_run(root, chat)
        if (
            not active(run)
            or run["phase"] != "claimed"
            or run.get("claim_generation") != generation
            or time.time() >= run["receipt_expires"]
            or not live_worker(root, run["run"])
        ):
            return DENY
        endpoint = endpoint_for(run)
        if (
            arguments
            != {"tenant": run["tenant"], "reference": run["receipt"], "response_format": "text"}
            or (
                "mcp_server_url" in payload
                and payload["mcp_server_url"] != endpoint.origin + "/mcp"
            )
            or not active_enrollment(root, endpoint, run["tenant"])
        ):
            return DENY
        terminal(root, run, "dispatched")
    return {"permission": "allow"}


def handle_hook(root, event, payload):
    if payload.get("hook_event_name") != event:
        return DENY if event == "beforeMCPExecution" and guarded_tool(payload) else {}
    if (
        event == "beforeSubmitPrompt"
        and isinstance(payload.get("prompt"), str)
        and payload["prompt"].strip() in CONTROLS
    ):
        private_root(root)
        with lock(root / "control.lock"):
            submit(root, payload)
    elif event in ("preToolUse", "beforeShellExecution"):
        source = payload.get("tool_input") if event == "preToolUse" else payload
        if isinstance(source, dict) and (args := parse_command(source.get("command"))) is not None:
            private_root(root)
            return shell_hook(root, event, payload, source, args)
    elif event == "beforeMCPExecution" and guarded_tool(payload):
        private_root(root)
        return dispatch(root, payload)
    return {}


def checkpoint_delivery(path, replay):
    updated = {**replay, "pending": replay["pending"][1:]}
    save_state(path, updated)
    replay.update(updated)


def run_delivery(client, path, replay, stopped, ready):  # noqa: PLR0912 (one lease loop)
    if stopped():
        return None
    params = {"tenant": replay["tenant"]}
    fence, deadline, version = lease(client, "AcquireListener", params)
    params["fence"] = fence
    announced = False
    try:
        discard_unsupported(path, replay, version)
        while not stopped():
            pending = replay["pending"]
            margin = 5 if pending else 15
            if time.monotonic() + margin >= deadline:
                _, deadline, version = lease(client, "RenewListener", params)
                discard_unsupported(path, replay, version)
                pending = replay["pending"]
                if time.monotonic() + (5 if pending else 15) >= deadline:
                    raise Refused("Listener lease has insufficient time remaining.")
            if stopped():
                return None
            if not pending:
                request = delivery_params(params, version, limit=CAPACITY, waitSeconds=10)
                if replay["cursor"] is not None:
                    request["cursor"] = replay["cursor"]
                page = client.request("ReplayDeliveries", request, timeout=12)
                if time.monotonic() >= deadline:
                    raise Refused("Listener lease expired.")
                record_page(path, replay, page, CAPACITY, version)
                if not announced and not stopped():
                    ready()
                    announced = True
                continue
            event = pending[0]
            result = client.request(
                "FetchDelivery", delivery_params(params, version, sequence=event["sequence"])
            )
            available = fetch_available(result, event, require_reference=True)
            if stopped():
                return None
            if time.monotonic() >= deadline:
                raise Refused("Listener lease expired.")
            if available:
                return result["reference"]
            checkpoint_delivery(path, replay)
    finally:
        with suppress(*ERRORS):
            client.request("ReleaseListener", params)
    return None


def run_worker(root, args):
    run_id = args[1]
    with lock(worker_path(root, run_id), blocking=False):
        with lock(root / "control.lock"):
            chat, _, _ = consume_permit(root, args)
            run = update_run(root, current_run(root, chat), started=True)
        deadline = time.monotonic() + min(LIFETIME, max(0, run["expires"] - time.time()))
        cancelled = False

        def cancel(_signum, _frame):
            nonlocal cancelled
            cancelled = True

        signal.signal(signal.SIGINT, cancel)
        signal.signal(signal.SIGTERM, cancel)

        def current():
            return record(run_path(root, run_id))

        def listening(state):
            return not cancelled and time.monotonic() < deadline and active(state)

        def stopped():
            if not active_enrollment(root, endpoint, tenant):
                raise Refused("Listener enrollment changed.")
            with lock(root / "control.lock"):
                return not listening(current())

        def ready():
            with lock(root / "control.lock"):
                state = current()
                if listening(state):
                    update_run(root, state, phase="listening")

        reason = ""
        try:
            endpoint = endpoint_for(run)
            tenant = run["tenant"]
            enrollment, key = hosted_enrollment(root, endpoint, tenant)
            client = A2AClient(load_credential(key), endpoint)
            with open_state(enrollment / "replay", tenant) as (path, replay):
                reference = run_delivery(client, path, replay, stopped, ready)
                if reference is not None and not stopped():
                    with lock(root / "control.lock"):
                        state = current()
                        if listening(state):
                            ticket = secrets.token_urlsafe(24)
                            # Preserve the pending event if stop won during lease release.
                            checkpoint_delivery(path, replay)
                            update_run(
                                root,
                                state,
                                phase="receipt-ready",
                                receipt=reference,
                                ticket=digest(ticket),
                                receipt_expires=time.time() + RECEIPT_TTL,
                            )
                            print(f"{MARKER} {run_id} {ticket}", flush=True)
            while reference is not None and not stopped():
                time.sleep(0.2)
        except ERRORS as error:
            reason = failure_reason(error)
        finally:
            with lock(root / "control.lock"):
                state = current()
                if state["phase"] in ACTIVE and (
                    state["phase"] != "claimed" or state.get("receipt")
                ):
                    phase = "failed" if reason else "stopped" if cancelled else "expired"
                    terminal(root, state, phase, reason)


def hook_response(root, event, payload):
    try:
        return handle_hook(root, event, payload)
    except ERRORS:
        return {} if event == "beforeSubmitPrompt" else DENY


def main():
    args = sys.argv[1:]
    match args:
        case ["hook", event]:
            try:
                data = sys.stdin.buffer.read(MAX_HOOK_BYTES + 1)
                payload = json.loads(data) if len(data) <= MAX_HOOK_BYTES else None
                result = hook_response(STATE, event, payload) if isinstance(payload, dict) else {}
            except ERRORS:
                result = {}
            print(json.dumps(result))
            return 0
    try:
        invocation(args)
        private_root(STATE)
        if args[0] == "worker":
            run_worker(STATE, args)
        else:
            print(json.dumps(execute(STATE, args)))
        return 0
    except ERRORS:
        if args[:1] != ["worker"]:
            print('{"phase":"refused","message":"Cursor listener authorization is unavailable."}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
