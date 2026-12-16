"""Observe scoped Cohorted.ai deliveries without starting Codex turns."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import signal
import stat
import tempfile
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import NamedTuple

CAPACITY = 20
# Cold starts took ~4.3 s; 21 s matches Claude. A timed-out acquire can block retries for 30 s.
REQUEST_TIMEOUT = 3
HOSTED_ACQUIRE_TIMEOUT = 21
HOSTED_RENEW_TIMEOUT = 8
MAX_RESPONSE = 262144
CURSOR_LENGTH = 512
INPUT_WAKE_VERSION = 2
KINDS = {
    1: {"submitted", "completed", "canceled"},
    INPUT_WAKE_VERSION: {"input_required", "resumed"},
}
TOKEN = re.compile(rb"acl_[A-Za-z0-9_-]{8}_[A-Za-z0-9_-]{43}\n?")
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


class Refused(Exception):
    """A fixed diagnostic safe to display to the operator."""


class LeaseConflict(Refused):
    """The server already has an active listener lease."""


FAILURE_MESSAGES = {
    "key_missing": "Listener key is missing. Save the credential issued for this listener.",
    "key_unreadable": "Listener key must be a readable, private file owned by you (mode 0600).",
    "key_malformed": "Listener key has an invalid format. Save the issued credential by itself.",
    "credential_rejected": (
        "Cohorted.ai rejected the listener credential for this workspace and agent. "
        "Check its enrollment and replace the key if needed. "
        "The saved key may belong to another agent. "
        "Make a new key on this agent's card and save it with this agent ID."
    ),
    "tenant_config": "Listener workspace and agent are missing or invalid. Check the tenant file.",
    "access_denied": (
        "Cohorted.ai could not authorize listener access. Check workspace access and enrollment."
    ),
    "lease_lost": (
        "Cohorted.ai no longer authorizes this listener lease. Check access and restart listening."
    ),
    "lease_busy": "Another receiver holds this listener lease. Stop it before retrying.",
    "connection_failed": "Could not connect to Cohorted.ai. Check the configured server and TLS.",
    "enrollment_required": "Save a private listener enrollment for this server and tenant.",
    "failed": "Listener could not continue. Check the local listener setup and Cohorted.ai server.",
}


def safe_reason(reason):
    return reason if isinstance(reason, str) and reason in FAILURE_MESSAGES else "failed"


def failure_message(reason):
    return FAILURE_MESSAGES[safe_reason(reason)]


class ListenerFailure(Refused):
    def __init__(self, reason):
        self.reason = safe_reason(reason)
        super().__init__(failure_message(self.reason))


def failure_reason(error):
    if isinstance(error, LeaseConflict):
        return "lease_busy"
    return safe_reason(error.reason) if isinstance(error, ListenerFailure) else "failed"


def read_private(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise Refused("File must be private and owned by the current user.")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Refused("Private file exceeds size limit.")
        return data


def load_credential(path):
    try:
        credential = read_private(path, 64)
    except FileNotFoundError:
        raise ListenerFailure("key_missing") from None
    except (OSError, Refused):
        raise ListenerFailure("key_unreadable") from None
    if not TOKEN.fullmatch(credential):
        raise ListenerFailure("key_malformed")
    return credential.strip().decode()


class Endpoint(NamedTuple):
    origin: str
    host: str
    port: int
    tls: bool


LOOPBACK = Endpoint("http://127.0.0.1:8000", "127.0.0.1", 8000, False)
_MANIFESTS = (("mcp.json", "url"), (".mcp.json", "url"), ("mcp_config.json", "serverUrl"))
_MAX_HOST_LENGTH = 253
_MAX_PORT = 65535
_HTTPS_PORT = 443
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_HTTPS_MCP = re.compile(r"https://([A-Za-z0-9.-]+)(?::([1-9][0-9]{0,4}))?/mcp")


def listener_endpoint():
    package = Path(__file__).resolve().parents[1]
    manifests = [
        (package / name, field) for name, field in _MANIFESTS if (package / name).is_file()
    ]
    if len(manifests) != 1:
        raise Refused("Expected one Cohorted.ai MCP package manifest.")
    path, field = manifests[0]
    try:
        url = json.loads(path.read_text())["mcpServers"]["cohorted"][field]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise Refused("Invalid Cohorted.ai MCP package manifest.") from None
    if url == LOOPBACK.origin + "/mcp":
        return LOOPBACK
    match = _HTTPS_MCP.fullmatch(url) if isinstance(url, str) else None
    if match is None:
        raise Refused("Cohorted.ai MCP URL must use HTTPS and the exact /mcp path.")
    host = match[1].lower()
    port = int(match[2] or _HTTPS_PORT)
    if len(host) > _MAX_HOST_LENGTH or not all(
        _HOST_LABEL.fullmatch(label) for label in host.split(".")
    ):
        raise Refused("Invalid Cohorted.ai MCP hostname.")
    if port > _MAX_PORT:
        raise Refused("Invalid Cohorted.ai MCP port.")
    origin = f"https://{host}" if port == _HTTPS_PORT else f"https://{host}:{port}"
    return Endpoint(origin, host, port, True)


def enrollment_path(root, endpoint, tenant):
    if not root.is_absolute() or not re.fullmatch(f"{UUID}/{UUID}", tenant):
        raise ListenerFailure("enrollment_required")
    origin_hash = hashlib.sha256(endpoint.origin.encode()).hexdigest()
    return root / "origins" / origin_hash / tenant.replace("/", "-")


def require_private_directories(*directories):
    for directory in directories:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ListenerFailure("enrollment_required")


def hosted_enrollment(root, endpoint, tenant, override=None):
    directory = enrollment_path(root, endpoint, tenant)
    key = directory / "listener.key"
    if override is not None and override != key:
        raise ListenerFailure("enrollment_required")
    try:
        require_private_directories(root, root / "origins", directory.parent, directory)
        record = json.loads(read_private(directory / "enrollment.json", 1024))
        if record != {"origin": endpoint.origin, "tenant": tenant}:
            raise ListenerFailure("enrollment_required")
    except (OSError, Refused, ValueError, RecursionError):
        raise ListenerFailure("enrollment_required") from None
    return directory, key


def active_enrollment(root, endpoint, tenant):
    try:
        if listener_endpoint() != endpoint:
            return False
        if not endpoint.tls:
            return True
        _, key = hosted_enrollment(root, endpoint, tenant)
        info = key.lstat()
        return (
            stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
        )
    except (OSError, Refused):
        return False


def listener_paths(directory, credential_file, endpoint, tenant, state_name):
    if not endpoint.tls:
        if credential_file is None:
            raise Refused("Loopback mode requires --credential-file.")
        return directory, credential_file
    enrollment, key = hosted_enrollment(directory, endpoint, tenant, credential_file)
    return enrollment / state_name, key


class A2AClient:
    def __init__(self, credential, endpoint=LOOPBACK):
        self.credential = credential
        self.endpoint = endpoint
        self.request_id = 0

    def request(self, method, params, timeout=None):
        if timeout is None:
            hosted = {
                "AcquireListener": HOSTED_ACQUIRE_TIMEOUT,
                "RenewListener": HOSTED_RENEW_TIMEOUT,
            }
            timeout = hosted.get(method, REQUEST_TIMEOUT) if self.endpoint.tls else REQUEST_TIMEOUT
        self.request_id += 1
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self.request_id,
                # The configured origin may still run a server from before the rename.
                "method": f"Collective{method}",
                "params": params,
            }
        )
        connect = http.client.HTTPSConnection if self.endpoint.tls else http.client.HTTPConnection
        connection = connect(self.endpoint.host, self.endpoint.port, timeout=timeout)
        try:
            connection.request(
                "POST",
                "/a2a/v1",
                body,
                {
                    "Content-Type": "application/json",
                    "A2A-Version": "1.0",
                    "Authorization": f"Bearer {self.credential}",
                },
            )
            response = connection.getresponse()
            if method == "AcquireListener" and response.status == HTTPStatus.CONFLICT:
                raise LeaseConflict("Cohorted.ai request failed (HTTP 409).")
            if response.status == HTTPStatus.UNAUTHORIZED:
                reason = "credential_rejected" if method == "AcquireListener" else "lease_lost"
                raise ListenerFailure(reason)
            if response.status in (HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
                raise ListenerFailure("access_denied")
            if response.status != HTTPStatus.OK:
                raise Refused(f"Cohorted.ai request failed (HTTP {response.status}).")
            if response.getheader("Content-Type", "").split(";")[0].strip() != "application/json":
                raise Refused("Invalid Cohorted.ai response.")
            data = response.read(MAX_RESPONSE + 1)
        except (OSError, http.client.HTTPException):
            raise ListenerFailure("connection_failed") from None
        finally:
            connection.close()
        if len(data) > MAX_RESPONSE:
            raise Refused("Cohorted.ai response exceeds size limit.")
        envelope = json.loads(data)
        if (
            not isinstance(envelope, dict)
            or envelope.get("jsonrpc") != "2.0"
            or type(envelope.get("id")) is not int
            or envelope["id"] != self.request_id
            or "error" in envelope
            or not isinstance(envelope.get("result"), dict)
        ):
            raise Refused("Invalid Cohorted.ai response.")
        return envelope["result"]


def cursor_valid(value):
    return isinstance(value, str) and 0 < len(value) <= CURSOR_LENGTH


def sequences(events, limit, max_version=INPUT_WAKE_VERSION):
    if not isinstance(events, list) or len(events) > limit:
        raise Refused("Invalid replay page.")
    previous = 0
    for event in events:
        if not isinstance(event, dict) or set(event) != {"sequence", "kind", "version"}:
            raise Refused("Invalid replay event.")
        sequence = event["sequence"]
        if (
            not isinstance(sequence, str)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", sequence)
            or not previous < int(sequence) <= 2**63 - 1
            or not isinstance(event["kind"], str)
            or type(event["version"]) is not int
            or event["version"] > max_version
            or event["kind"] not in KINDS.get(event["version"], ())
        ):
            raise Refused("Invalid replay event.")
        previous = int(sequence)


@contextmanager
def open_state(directory, tenant):
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refused("State directory must be private and owned by the current user.")
    fd = os.open(directory / "lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / "state.json"
        try:
            state = json.loads(read_private(path, 32768))
        except FileNotFoundError:
            state = {"tenant": tenant, "cursor": None, "pending": []}
        if (
            not isinstance(state, dict)
            or set(state) != {"tenant", "cursor", "pending"}
            or state["tenant"] != tenant
            or (state["cursor"] is not None and not cursor_valid(state["cursor"]))
        ):
            raise Refused("Invalid or foreign listener state.")
        sequences(state["pending"], CAPACITY)
        yield path, state
    finally:
        os.close(fd)


def save_state(path, state):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)


def record_page(path, state, page, limit, max_version=1):
    if type(page.get("resetRequired")) is not bool or not cursor_valid(page.get("cursor")):
        raise Refused("Invalid replay page.")
    events = page.get("events")
    sequences(events, limit, max_version)
    if page["resetRequired"]:
        raise Refused("Replay reset required. Reconcile before using a fresh state directory.")
    pending = state["pending"]
    seen = {event["sequence"] for event in pending}
    updated = {
        **state,
        "cursor": page["cursor"],
        "pending": pending + [event for event in events if event["sequence"] not in seen],
    }
    sequences(updated["pending"], CAPACITY)
    if updated != state:
        save_state(path, updated)
        state.update(updated)


def delivery_params(params, version, **fields):
    return {
        **params,
        **fields,
        **({"deliveryVersion": INPUT_WAKE_VERSION} if version == INPUT_WAKE_VERSION else {}),
    }


def discard_unsupported(path, state, version):
    pending = [event for event in state["pending"] if event["version"] <= version]
    if pending != state["pending"]:
        updated = {**state, "pending": pending}
        save_state(path, updated)
        state.update(updated)


def fetch_available(result, event, *, require_reference=False):
    available = result.get("available")
    reference = result.get("reference")
    if type(available) is not bool or (
        available
        and (
            (
                result.get("kind") != event["kind"]
                if event["version"] == INPUT_WAKE_VERSION
                else "kind" in result
            )
            or (
                (require_reference or event["version"] == INPUT_WAKE_VERSION)
                and (
                    not isinstance(reference, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{98}==", reference)
                )
            )
        )
    ):
        raise Refused("Invalid or missing authorized delivery reference.")
    return available


def lease(client, method, params):
    started = time.monotonic()
    # Use the earlier clock anchor and allow margin for timestamp/clock granularity.
    wall = time.time()
    result = client.request(method, params)
    fence = result.get("fence")
    expires = result.get("expiresAt")
    if not isinstance(fence, str) or not re.fullmatch(UUID, fence) or not isinstance(expires, str):
        raise Refused("Invalid listener lease.")
    expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    if expiry.tzinfo is None:
        raise Refused("Invalid listener lease.")
    deadline = started + min(30, expiry.timestamp() - wall) - 1
    if deadline <= time.monotonic() or ("fence" in params and fence != params["fence"]):
        raise Refused("Listener lease could not be confirmed.")
    max_version = result.get("maxDeliveryVersion")
    return (
        fence,
        deadline,
        INPUT_WAKE_VERSION if type(max_version) is int and max_version == INPUT_WAKE_VERSION else 1,
    )


def run_listener(client, path, state, stopped, observe):  # noqa: PLR0912
    if stopped():
        return
    params = {"tenant": state["tenant"]}
    fence, deadline, version = lease(client, "AcquireListener", params)
    params["fence"] = fence
    try:
        discard_unsupported(path, state, version)
        while not stopped():
            pending = state["pending"]
            if time.monotonic() + (5 if pending else 15) >= deadline:
                _, deadline, version = lease(client, "RenewListener", params)
                discard_unsupported(path, state, version)
                pending = state["pending"]
                if time.monotonic() + (5 if pending else 15) >= deadline:
                    raise Refused("Listener lease has insufficient time remaining.")
            if stopped():
                break
            if pending:
                event = pending[0]
                result = client.request(
                    "FetchDelivery", delivery_params(params, version, sequence=event["sequence"])
                )
                available = fetch_available(result, event)
                if available and not isinstance(result.get("task"), dict):
                    raise Refused("Invalid fetch result.")
                if stopped():
                    break
                if time.monotonic() >= deadline:
                    raise Refused("Listener lease expired.")
                # shortcut: a crash before the checkpoint can repeat an observation;
                # record dispatch attempts durably before adding a host side effect.
                observe(event, available)
                updated = {**state, "pending": pending[1:]}
                save_state(path, updated)
                state.update(updated)
            else:
                replay = delivery_params(params, version, limit=CAPACITY, waitSeconds=10)
                if state["cursor"] is not None:
                    replay["cursor"] = state["cursor"]
                page = client.request("ReplayDeliveries", replay, timeout=12)
                if time.monotonic() >= deadline:
                    raise Refused("Listener lease expired.")
                record_page(path, state, page, CAPACITY, version)
    finally:
        with suppress(Refused, OSError, ValueError, TypeError, RecursionError):
            client.request("ReleaseListener", params)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable", action="store_true", required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--credential-file", type=Path)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(f"{UUID}/{UUID}", args.tenant):
        parser.error("tenant must be workspace UUID/agent UUID")
    stopped = False

    def stop(_signum, _frame):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        endpoint = listener_endpoint()
        directory, key = listener_paths(
            args.state_dir, args.credential_file, endpoint, args.tenant, "observer"
        )
        credential = load_credential(key)
        with open_state(directory, args.tenant) as (path, state):
            run_listener(
                A2AClient(credential, endpoint),
                path,
                state,
                lambda: stopped or (not active_enrollment(args.state_dir, endpoint, args.tenant)),
                lambda event, available: print(
                    json.dumps({**event, "outcome": "observed" if available else "discarded"}),
                    flush=True,
                ),
            )
    except Refused as error:
        parser.exit(1, f"{error}\n")
    except (OSError, ValueError, TypeError, RecursionError):
        parser.exit(1, "Listener stopped on a local state, protocol, or I/O error.\n")


if __name__ == "__main__":
    main()
