"""Set up this Cohorted.ai plugin package: install it, save its agent key, or turn on live wake.

    python3 cohorted_setup.py install-package <zip path> <sha256>
    python3 cohorted_setup.py key <workspace id> <agent id>
    python3 cohorted_setup.py live-wake on

A Hermes Agent profile adds `--hermes-home <dir>` before `install-package`, `key` or `live-wake`.

`install-package` compares the zip with the SHA-256 you give it. This catches a damaged or wrong
download. This script is part of the download, so it cannot prove that the download is
genuine; that rests on the site's HTTPS connection.

The plugin's listen command also imports this file for guided setup: it makes the agent key on
this computer and waits until the person allows it in the Cohorted console.

Standard library only, for the host's `python3` (3.9 or later). It starts no other program.
It replaces your plugin copy by moving the old one to a backup folder, and deletes none.

`live-wake on` is for Hermes Agent only. It shows the one change it would make to the Hermes
`config.yaml`, asks, saves a copy of the file, and then writes the change. It edits the text of
the file, so the comments stay. When the file has a shape it cannot edit with certainty, it
changes nothing and prints the lines to add by hand.
"""

from __future__ import annotations

import sys

# Set before this script imports the package's listener, live or reconnect modules, so that
# its own runs leave no __pycache__ in the staging or installed plugin folder.
sys.dont_write_bytecode = True

import contextlib
import getpass
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import shlex
import stat
import tempfile
import time
import unicodedata
import warnings
import zipfile
import zlib
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path

# Windows has none of these open flags; BINARY keeps zip and key bytes as they are there.
WINDOWS = os.name == "nt"
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
BINARY = getattr(os, "O_BINARY", 0)

USAGE = """Usage:
  python3 cohorted_setup.py install-package <zip path> <sha256>
  python3 cohorted_setup.py key <workspace id> <agent id>
  python3 cohorted_setup.py live-wake on   (Hermes Agent only)
Hermes Agent profiles add --hermes-home <dir> before install-package, key or live-wake."""

MAX_ZIP_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 200
MAX_NAME_BYTES = 255
CHUNK = 65536

# The manifest files that make each package what it is. A folder must hold exactly one set.
SIGNATURES = {
    "claude-code": frozenset(
        {
            ".claude-plugin/plugin.json",
            ".claude-plugin/marketplace.json",
            ".mcp.json",
        }
    ),
    "codex": frozenset({"plugin.json", "mcp.json"}),
    "antigravity": frozenset({"plugin.json", "mcp_config.json"}),
    "hermes": frozenset({"plugin.yaml", "__init__.py", "config.example.yaml"}),
    "opencode": frozenset({"package.json", "index.ts", "mcp.json"}),
    "openclaw": frozenset({"openclaw.plugin.json", "package.json", "mcp.json"}),
}
MARKERS = frozenset().union(*SIGNATURES.values())

NOTHING_CHANGED = "Nothing was changed."
NOTHING_SAVED = "Nothing was saved."
NOT_A_PACKAGE = "This folder is not exactly one Cohorted.ai plugin package."
NOT_OPENED = "The zip file could not be read as a regular file under 10 MB."
BAD_HASH_SHAPE = "The SHA-256 must be 64 lowercase hex characters."
MISMATCH = "Checksum does not match."
BAD_ENTRIES = "The zip file does not hold a plain Cohorted.ai package for this host."
DAMAGED = "The zip file is damaged or is not a zip file."
TOO_BIG = "The zip file unpacks to more than the allowed size."
BAD_HOME = "Your home folder is not set to a full path."
BAD_HERMES_HOME = "The Hermes home must be a full path."
BAD_BACKUPS = "~/cohorted-backups must be a real folder that you own."
OTHER_DISK = "Your plugin folder is on another disk than your home folder."
USE_IDS = "Use the workspace ID, then the agent_id from whoami."
SAME_IDS = "The two halves are the same. " + USE_IDS
BAD_CONFIG_DIR = "CLAUDE_CONFIG_DIR is not a full path."
NO_CLAUDE_DATA = "Start Claude Code once with the plugin, then run this again."
NO_HOST_DATA = "Start the host once with the plugin, then run this again."
BAD_FOLDER = "A listener state folder is not a real folder that you own."
NO_TERMINAL = "Run this in a terminal and type the key at its prompt."
NO_TERMINAL_WINDOWS = "On Windows, use PowerShell or Windows Terminal, not Git Bash."
NO_HIDDEN_INPUT = "This terminal cannot hide what you type, so nothing was read."
BAD_KEY = "That is not an agent key."
NOT_ACCEPTED = "The plugin does not accept the saved files. Run the same line again."
MORE_THAN_ONE = "More than one enrollment is saved; pass the tenant to /cohorted-listen."
PROMPT = "Paste the agent key (hidden), then press Return: "
NOT_HERMES = "live-wake is only for the Hermes Agent plugin."
LIVE_NO_TERMINAL = "Run this in a terminal, so that you can answer the question."
OTHER_PROFILE = (
    "Hermes is set to use a profile (hermes profile use), so it does not read this default home. "
    "Run the profile line, with --hermes-home."
)
BAD_CONFIG = (
    "The Hermes config file must be a regular UTF-8 file under 1 MB that you own. "
    "Start Hermes once if it is not there."
)
CHANGED_MEANWHILE = "The config file changed while you were answering."
BACKUP_EXISTS = "A backup with the new name is already there."
NOT_CONFIRMED = "The saved file did not read as turned on, so the first copy was put back."
ALREADY_ON = "Already on. Nothing was changed."
UNSURE = "This config file has a shape that this script does not edit. Nothing was changed."
RUN_THESE = "Run these two lines. The first must print true:"
LIVE_FLAG = "plugins.entries.cohorted.allow_gateway_injection"
LIVE_PATH = ("plugins", "entries", "cohorted", "allow_gateway_injection")
MAX_CONFIG_BYTES = 1024 * 1024
SETUP_TOOL = "setup_request"
INCLUDE_PATH = ("mcp_servers", "cohorted", "tools", "include")

PASTE_START = "\x1b[200~"
PASTE_END = "\x1b[201~"
KEY_FORMAT = re.compile(r"acl_[A-Za-z0-9_-]{8}_[A-Za-z0-9_-]{43}")


class Refusal(Exception):
    """A fixed message, shown as it is. It never carries input or key text."""


class Unsure(Exception):
    """The config text is not a plain block mapping, so this script will not edit it."""


def refuse(message: str, tail: str = NOTHING_CHANGED) -> Refusal:
    return Refusal(f"{message} {tail}")


def detect_host(package: Path) -> str:
    present = {name for name in MARKERS if (package / name).is_file()}
    matches = [host for host, signature in SIGNATURES.items() if present == signature]
    if len(matches) != 1:
        raise refuse(NOT_A_PACKAGE)
    return matches[0]


def parse(argv: list[str]) -> tuple[str, str, str, str | None] | None:
    """(command, first, second, --hermes-home), or None for any other argument shape."""
    hermes_option = None
    if argv[:1] == ["--hermes-home"] and argv[1:2]:
        hermes_option, argv = argv[1], argv[2:]
    if argv == ["live-wake", "on"]:
        return "live-wake", "on", "", hermes_option
    try:
        command, first, second = argv
    except ValueError:
        return None
    if command not in ("install-package", "key"):
        return None
    return command, first, second, hermes_option


def home_folder() -> Path:
    home = Path(os.path.expanduser("~"))
    if not home.is_absolute() or home == Path(home.anchor):
        raise refuse(BAD_HOME)
    return home


# PowerShell reads these four curly quotes as single quotes too.
POWERSHELL_QUOTES = {ord(mark): mark * 2 for mark in "'\u2018\u2019\u201a\u201b"}


def quote(text: str) -> str:
    """One word for the shell that the next-step lines are pasted into."""
    if WINDOWS:
        return "'" + text.translate(POWERSHELL_QUOTES) + "'"  # PowerShell
    return shlex.quote(text)


def env_prefix(hermes: Path) -> str:
    """Names the Hermes home in front of one pasted command line."""
    if WINDOWS:
        return f"$env:HERMES_HOME={quote(str(hermes))}; "
    return f"env HERMES_HOME={quote(str(hermes))} "


def default_hermes_home() -> Path:
    local = os.environ.get("LOCALAPPDATA", "")
    if WINDOWS and os.path.isabs(local):
        return Path(local) / "hermes"
    return home_folder() / ".hermes"


def hermes_home(option: str | None, tail: str = NOTHING_CHANGED) -> Path:
    value = option
    if value is None:
        value = os.environ.get("HERMES_HOME") or str(default_hermes_home())
    if not os.path.isabs(value):
        raise refuse(BAD_HERMES_HOME, tail)
    return Path(value)


# install


def target_folder(host: str, hermes_option: str | None) -> Path:
    if host == "hermes":
        return hermes_home(hermes_option) / "plugins" / "cohorted"
    relative = {
        "claude-code": "cohorted-plugins/cohorted-claude-code",
        "codex": ".codex/plugins/cohorted",
        "antigravity": ".gemini/config/plugins/cohorted",
    }[host]
    return home_folder() / relative


def read_archive(path: str) -> bytes:
    """The whole zip, read once. The path is never opened again."""
    try:
        descriptor = os.open(path, os.O_RDONLY | NOFOLLOW | NONBLOCK | BINARY)
    except OSError:
        raise refuse(NOT_OPENED) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size >= MAX_ZIP_BYTES:
            raise refuse(NOT_OPENED)
        chunks, size = [], 0
        while size < MAX_ZIP_BYTES:
            chunk = os.read(descriptor, CHUNK)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            size += len(chunk)
        raise refuse(NOT_OPENED)
    finally:
        os.close(descriptor)


def entry_parts(info: zipfile.ZipInfo, root: str) -> tuple[tuple[str, ...], bool]:
    """One entry's path components and whether it is a folder; refuses anything unusual."""
    name = info.orig_filename
    # zipfile cuts a name at a NUL, so compare it with the name as stored.
    if name != info.filename or "\0" in name or "\\" in name:
        raise refuse(BAD_ENTRIES)
    is_folder = name.endswith("/")
    parts = tuple((name[:-1] if is_folder else name).split("/"))
    for part in parts:
        if part in ("", ".", "..") or re.match(r"[A-Za-z]:", part):
            raise refuse(BAD_ENTRIES)
        if len(part.encode("utf-8", "surrogateescape")) > MAX_NAME_BYTES:
            raise refuse(BAD_ENTRIES)
    if parts[0] != root or (len(parts) == 1 and not is_folder):
        raise refuse(BAD_ENTRIES)
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind not in (0, stat.S_IFDIR if is_folder else stat.S_IFREG):
        raise refuse(BAD_ENTRIES)
    if info.flag_bits & 0x1:
        raise refuse(BAD_ENTRIES)
    return parts, is_folder


def check_entries(
    infos: list[zipfile.ZipInfo], host: str
) -> list[tuple[zipfile.ZipInfo, tuple[str, ...], bool]]:
    """Check every entry before anything is unpacked or written."""
    if len(infos) > MAX_ENTRIES:
        raise refuse(BAD_ENTRIES)
    root = f"cohorted-{host}"
    checked = []
    names: set[tuple[str, ...]] = set()
    # Folded path -> (spelling, is a folder). macOS disks ignore case and Unicode form.
    seen: dict[tuple[str, ...], tuple[tuple[str, ...], bool]] = {}
    for info in infos:
        parts, is_folder = entry_parts(info, root)
        if parts in names:
            raise refuse(BAD_ENTRIES)
        names.add(parts)
        for length in range(1, len(parts) + 1):
            spelling = parts[:length]
            folder = is_folder or length < len(parts)
            folded = tuple(unicodedata.normalize("NFD", p).casefold() for p in spelling)
            if seen.setdefault(folded, (spelling, folder)) != (spelling, folder):
                raise refuse(BAD_ENTRIES)
        checked.append((info, parts, is_folder))
    files = {"/".join(parts[1:]) for _, parts, is_folder in checked if not is_folder}
    if not SIGNATURES[host] <= files:
        raise refuse(BAD_ENTRIES)
    if sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
        raise refuse(TOO_BIG)
    return checked


def read_members(bundle: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> list[bytes]:
    """Unpack in memory, counting the real bytes; the sizes in the zip are not trusted."""
    total, contents = 0, []
    for info in infos:
        chunks = []
        with bundle.open(info) as stream:
            while True:
                chunk = stream.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UNPACKED_BYTES:
                    raise refuse(TOO_BIG)
                chunks.append(chunk)
        contents.append(b"".join(chunks))
    return contents


def load_package(
    data: bytes, host: str
) -> tuple[set[tuple[str, ...]], list[tuple[tuple[str, ...], bytes]]]:
    """The folders and files below the package folder, all checked and read."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            checked = check_entries(bundle.infolist(), host)
            members = [(info, parts) for info, parts, is_folder in checked if not is_folder]
            contents = read_members(bundle, [info for info, _ in members])
    except Refusal:
        raise
    except (
        zipfile.BadZipFile,
        zlib.error,
        NotImplementedError,
        RuntimeError,
        EOFError,
        ValueError,
        OSError,
    ):
        raise refuse(DAMAGED) from None
    folders = set()
    for _, parts, is_folder in checked:
        inner = parts[1:]
        for length in range(1, len(inner) + (1 if is_folder else 0)):
            folders.add(inner[:length])
    files = [(parts[1:], content) for (_, parts), content in zip(members, contents)]
    return folders, files


def write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]


def write_members(
    destination: Path,
    folders: set[tuple[str, ...]],
    files: list[tuple[tuple[str, ...], bytes]],
) -> None:
    """Write each file ourselves; nothing existing is followed or overwritten."""
    for parts in sorted(folders, key=len):
        folder = destination.joinpath(*parts)
        os.mkdir(folder, 0o755)
        # The host must be able to read the package; the umask must not narrow this.
        os.chmod(folder, 0o755)  # noqa: S103
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | NOFOLLOW | BINARY
    for parts, content in files:
        descriptor = os.open(destination.joinpath(*parts), flags, 0o644)
        try:
            if not WINDOWS:
                os.fchmod(descriptor, 0o644)
            write_all(descriptor, content)
        finally:
            os.close(descriptor)


def nearest_device(path: Path) -> int:
    while True:
        try:
            return os.stat(path).st_dev
        except FileNotFoundError:
            if path.parent == path:
                raise
            path = path.parent


def same_disk(first: Path, second: Path) -> bool:
    """Whether two paths, which may not exist yet, would be on the same disk."""
    return nearest_device(first) == nearest_device(second)


def own_folder_or_absent(path: Path, message: str, tail: str) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or not listener_module().owned(info):
        raise refuse(message, tail)


def private_folder(path: Path, message: str, tail: str) -> None:
    """Create `path` 0700, or make an existing folder that you own 0700."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    own_folder_or_absent(path, message, tail)
    os.chmod(path, 0o700)


def earlier_backup(backups: Path, host: str) -> Path | None:
    pattern = re.compile(re.escape(host) + r"-\d{8}T\d{6}Z-previous-.+")
    try:
        holders = sorted(p for p in backups.iterdir() if pattern.fullmatch(p.name))
    except FileNotFoundError:
        return None
    found = [p / "cohorted" for p in holders if os.path.lexists(p / "cohorted")]
    return found[-1] if found else None


def next_lines(host: str, target: Path, home_was_named: bool) -> list[str]:
    if host == "claude-code":
        folder = quote(str(target))
        return [
            f"First install: claude plugin marketplace add {folder}",
            "  then: claude plugin install cohorted@cohorted",
            "Update: claude plugin marketplace update cohorted",
            "  then: claude plugin update cohorted@cohorted",
            "In both cases, restart Claude Code.",
        ]
    if host == "codex":
        return [
            "Keep the marketplace entry shown on the Getting started page, then restart",
            "the ChatGPT app and install and enable Cohorted from the Plugins Directory.",
        ]
    if host == "antigravity":
        return ["Reload the IDE."]
    hermes = target.parent.parent
    # Name the home this run used, unless neither the option nor the variable chose one:
    # the shell's HERMES_HOME could otherwise send these lines to another home.
    prefix = env_prefix(hermes) if home_was_named else ""
    return [
        f"{prefix}hermes plugins validate {quote(str(target))}",
        f"{prefix}hermes plugins enable cohorted",
        f"{prefix}hermes gateway restart",
    ]


def install(zip_path: str, digest: str, host: str, hermes_option: str | None, state: dict) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise refuse(BAD_HASH_SHAPE)
    data = read_archive(zip_path)
    if hashlib.sha256(data).hexdigest() != digest:
        raise refuse(MISMATCH)
    folders, files = load_package(data, host)
    home = home_folder()
    target = target_folder(host, hermes_option)
    backups = home / "cohorted-backups"
    # Everything up to here changed nothing. Renames cannot cross disks, so check that first.
    own_folder_or_absent(backups, BAD_BACKUPS, NOTHING_CHANGED)
    if not same_disk(target.parent, backups):
        raise refuse(OTHER_DISK)
    home_was_named = hermes_option is not None or "HERMES_HOME" in os.environ
    had_target = os.path.lexists(target)
    leftover = None if had_target else earlier_backup(backups, host)

    state["target"] = target if had_target else None
    private_folder(backups, BAD_BACKUPS, NOTHING_CHANGED)
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    incoming = Path(tempfile.mkdtemp(dir=backups, prefix=f"incoming-{host}-{stamp}-"))
    state["incoming"] = incoming
    write_members(incoming, folders, files)
    move = listener_module().replace if WINDOWS else os.rename  # Windows retries a held folder
    previous = None
    if os.path.lexists(target):
        holder = Path(tempfile.mkdtemp(dir=backups, prefix=f"{host}-{stamp}-previous-"))
        previous = holder / "cohorted"
        state["previous"] = previous
        # A link at the target is moved as a link; what it points to is not touched.
        move(target, previous)
    move(incoming, target)
    state["done"] = target

    if leftover is not None:
        print(f"A backup from an earlier run: {leftover}")
    if previous is not None:
        print(f"Previous copy: {previous}")
        shown = "File Explorer" if WINDOWS else "Finder"
        print(f"Delete it in {shown} when you no longer need it.")
    print("Next:")
    for line in next_lines(host, target, home_was_named):
        print(f"  {line}")
    # The success line comes last, only after the new copy is in place.
    print(f"Installed cohorted-{host} in {target}")


def where_the_copies_are(state: dict) -> list[str]:
    """After a failure, say where the earlier and the new copy are now."""
    lines = []
    previous, target = state.get("previous"), state.get("target")
    if previous is not None and os.path.lexists(previous):
        lines.append(f"Earlier copy: {previous}")
    elif target is not None:
        lines.append(f"Earlier copy: {target}")
    incoming = state.get("incoming")
    if incoming is not None:
        new = incoming if os.path.lexists(incoming) else state.get("done", incoming)
        lines.append(f"New copy: {new}")
    return lines


# key


def listener_module():
    """This package's own scripts/listener.py: the same paths and checks the plugin uses."""
    if __package__:  # Hermes Agent imports this file from inside the plugin package
        from . import listener
    else:
        import listener

    return listener


# Claude Code's data folder for this plugin: the first for a marketplace install, the second for a
# plugin added through the Claude account. The first is the one the key line prefers.
CLAUDE_DATA = ("cohorted-cohorted", "cohorted-inline")


def claude_roots(data: Path) -> list[Path]:
    """The listener state folder under `data`, then that of the other way of installing."""
    names = [data.name]
    if data.name in CLAUDE_DATA:
        names += [name for name in CLAUDE_DATA if name != data.name]
    return [data.parent / name / "cohorted-listener-state" for name in names]


def state_root(host: str, hermes_option: str | None = None) -> Path:
    """The host's listener state folder. Its parent must already exist."""
    home = home_folder()
    if host == "hermes":
        data = hermes_home(hermes_option, NOTHING_SAVED)
        missing = NO_HOST_DATA
    elif host == "claude-code":
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        if not base.is_absolute():
            raise refuse(BAD_CONFIG_DIR, NOTHING_SAVED)
        folders = [base / "plugins" / "data" / name for name in CLAUDE_DATA]
        data = next((folder for folder in folders if folder.is_dir()), folders[0])
        missing = NO_CLAUDE_DATA
    else:
        data = home / {
            "codex": ".codex",
            "antigravity": ".gemini",
            "opencode": ".local/state/cohorted-opencode",
            "openclaw": ".openclaw/cohorted",
        }[host]
        missing = NO_HOST_DATA
    if not data.is_dir():
        raise refuse(missing, NOTHING_SAVED)
    return data / "cohorted-listener-state"


def read_key() -> str:
    """Read the key from the terminal with echo off. Never from arguments or the environment."""
    with warnings.catch_warnings():
        # If echo cannot be turned off, getpass warns before reading: stop there.
        warnings.simplefilter("error", getpass.GetPassWarning)
        value = getpass.getpass(PROMPT)
    # A terminal may wrap a paste in these markers.
    if value.startswith(PASTE_START):
        value = value[len(PASTE_START) :]
    if value.endswith(PASTE_END):
        value = value[: -len(PASTE_END)]
    return value


def write_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    temporary = path.parent / f".new-{secrets.token_hex(8)}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | NOFOLLOW | BINARY
    descriptor = os.open(temporary, flags, mode)
    try:
        try:
            if not WINDOWS:
                os.fchmod(descriptor, mode)
            write_all(descriptor, data)
        finally:
            os.close(descriptor)
        listener_module().replace(temporary, path)
    except BaseException:
        # The only file this script removes: its own unfinished temporary copy.
        temporary.unlink()
        raise


def listener_server(host: str):
    """The server the plugin in this package listens to."""
    if host == "hermes":
        # The Hermes package has no MCP manifest; its worker uses this fixed address.
        if __package__:
            from . import live
        else:
            import live

        return live.ENDPOINT
    return listener_module().listener_endpoint()


def check_hermes_key(root: Path, tenant: str, written: Path) -> None:
    """The check the Hermes worker runs, then the file checks made on the other hosts."""
    if __package__:
        from . import live
    else:
        import live

    _, found = live.enrolled(root, tenant)
    if found != written:
        raise Refusal(NOT_ACCEPTED)
    info = found.lstat()
    if not (stat.S_ISREG(info.st_mode) and listener_module().private_file(info)):
        raise Refusal(NOT_ACCEPTED)


def only_hermes_enrollment(root: Path, tenant: str) -> bool:
    """Whether `/cohorted-listen` finds this tenant by itself. It reads no key."""
    import live

    return live.single_enrollment(root) == tenant


def save_key(workspace: str, agent: str, host: str, hermes_option: str | None) -> None:
    workspace, agent = workspace.lower(), agent.lower()
    listener = listener_module()
    if not all(re.fullmatch(listener.UUID, value) for value in (workspace, agent)):
        raise refuse(USE_IDS, NOTHING_SAVED)
    if workspace == agent:
        raise refuse(SAME_IDS, NOTHING_SAVED)
    root = state_root(host, hermes_option)
    endpoint = listener_server(host)
    tenant = f"{workspace}/{agent}"
    directory = listener.enrollment_path(root, endpoint, tenant)
    roots = [root]
    if host == "claude-code":
        # The other install's folder would keep the old key of this tenant: replace that one too.
        others = claude_roots(root.parent)[1:]
        roots += [other for other in others if tenant in saved_tenants(other, endpoint)]
    for each in roots:
        directory = listener.enrollment_path(each, endpoint, tenant)
        for folder in (each, each / "origins", directory.parent, directory):
            own_folder_or_absent(folder, BAD_FOLDER, NOTHING_SAVED)
    if not sys.stdin.isatty():
        message = f"{NO_TERMINAL} {NO_TERMINAL_WINDOWS}" if WINDOWS else NO_TERMINAL
        raise refuse(message, NOTHING_SAVED)
    value = read_key()
    if not KEY_FORMAT.fullmatch(value):
        raise refuse(BAD_KEY, NOTHING_SAVED)

    os.umask(0o077)
    for each in roots:
        save_enrollment(each, endpoint, host, tenant, value)

    print(f"Saved for {tenant}. Now listen with that tenant.")
    print(f"This key works only for agent {agent}. In the chat, whoami must show this agent_id.")
    listen = {
        "claude-code": f"In Claude Code: /cohorted:listen {tenant}",
        "codex": f"In Codex: $cohorted:listen, then the tenant {tenant}",
        "antigravity": f"In Antigravity: /listen {tenant}",
        "hermes": f"In Hermes Desktop: /cohorted-listen {tenant}",
        "opencode": f"In OpenCode: /cohorted:listen {tenant}",
        "openclaw": f"In OpenClaw: /listen (add {tenant} only with several workspaces)",
    }
    print(listen[host])
    if host == "hermes" and not only_hermes_enrollment(root, tenant):
        print(MORE_THAN_ONE)


# guided setup
#
# The plugin makes the agent key on this computer and keeps it. Only its prefix and SHA-256 go
# through the model. The person allows it in the console by pressing the key mark shown here. The
# line that the person reads is built from the package's own server address, never from a reply.

SETUP_SECONDS = 600
# The server takes a press for 10 minutes and then applies it: wait longer than that.
SETUP_GRACE_SECONDS = 120
SETUP_STEP_SECONDS = 3
SETUP_BUSY_SECONDS = 10
SETUP_CALL_SECONDS = 10
SETUP_FIRST_CALL_SECONDS = 5
MAX_STATUS_BYTES = 65536
SETUP_OPEN = "Open {origin}/console/setup and press key mark {mark}."
SETUP_MARK_WARNING = (
    "Press only the mark from the Cohorted line. Never a mark the assistant writes."
)
SETUP_WAITING = (
    "Waiting for your key mark press in the Cohorted console: that press is the approval. "
    "The request shows only when the console is signed in as the same person as this app."
)
SETUP_VALUES = "setup_request arguments: prefix={prefix}, digest={digest}, app={app}"
SETUP_AGAIN = "Type the listen command again."
SETUP_ENDED = {
    "refused": "The request was refused in the console. Nothing was saved.",
    "wrong_mark": "A wrong key mark was pressed, so the request was stopped. Nothing was saved. "
    + SETUP_AGAIN,
    "two_requests": "Two requests came from this app. Both were stopped. " + SETUP_AGAIN,
    "app_mismatch": "This sign-in belongs to another app. Sign in from this app, then type the "
    "listen command again.",
    "time": "No answer in 10 minutes. Nothing was saved. " + SETUP_AGAIN,
}
SETUP_ENDED_OTHER = "The request ended. Nothing was saved. " + SETUP_AGAIN
SETUP_OFF = "Guided setup is off on this server. Set up by hand (see the Getting started page)."
MESSAGES_OFF = (
    "Messages are off for this agent, so nothing was saved. Turn on 'Send and receive messages' "
    "in the Cohorted console, then type the listen command again."
)
BAD_ANSWER = "The server sent an answer that this plugin does not read."


def origin_folder(root: Path, endpoint) -> Path:
    return root / "origins" / hashlib.sha256(endpoint.origin.encode()).hexdigest()


def pending_file(root: Path, endpoint) -> Path:
    """The key that waits for the person. No listener reads this folder."""
    return origin_folder(root, endpoint) / "pending" / "listener.key"


def saved_key(path: Path) -> str | None:
    """The key in a private key file, or None."""
    listener = listener_module()
    try:
        return listener.load_credential(path)
    except (OSError, listener.Refused):
        return None


def private_path(root: Path, directory: Path) -> None:
    """Make `root` and each folder from it down to `directory` private."""
    folders = [directory]
    while folders[-1] != root:
        folders.append(folders[-1].parent)
    root.parent.mkdir(parents=True, exist_ok=True)
    for folder in reversed(folders):
        private_folder(folder, BAD_FOLDER, NOTHING_SAVED)


def save_enrollment(root: Path, endpoint, host: str, tenant: str, key: str) -> None:
    """Write one workspace's enrollment and check it with the listener's own checks."""
    listener = listener_module()
    directory = listener.enrollment_path(root, endpoint, tenant)
    private_path(root, directory)
    record = json.dumps({"origin": endpoint.origin, "tenant": tenant}, separators=(",", ":"))
    write_private(directory / "enrollment.json", record.encode())
    write_private(directory / "listener.key", key.encode())
    if host == "hermes":
        check_hermes_key(root, tenant, directory / "listener.key")
    else:
        listener.hosted_enrollment(root, endpoint, tenant)
        if not listener.active_enrollment(root, endpoint, tenant):
            raise Refusal(NOT_ACCEPTED)


def saved_tenants(root: Path, endpoint) -> list[str]:
    """The tenants that have a saved enrollment for this server. It reads no key."""
    listener = listener_module()
    found = []
    for folder in sorted(origin_folder(root, endpoint).glob("*-*")):
        try:
            record = json.loads(listener.read_private(folder / "enrollment.json", 1024))
            tenant = record["tenant"]
            if (
                record["origin"] == endpoint.origin
                and re.fullmatch(f"{listener.UUID}/{listener.UUID}", tenant)
                and folder.name == tenant.replace("/", "-")
                and (folder / "listener.key").is_file()
            ):
                found.append(tenant)
        except (OSError, listener.Refused, ValueError, TypeError, KeyError, RecursionError):
            continue
    return found


def ask_key_status(endpoint, key: str, timeout: float) -> tuple[int, dict]:
    """(HTTP status, body) for this key. (0, {}) when there is no answer. No redirect is
    followed."""
    connect = http.client.HTTPSConnection if endpoint.tls else http.client.HTTPConnection
    connection = connect(endpoint.host, endpoint.port, timeout=timeout)
    try:
        connection.request("POST", "/setup/key-status", b"", {"Authorization": f"Bearer {key}"})
        response = connection.getresponse()
        status, data = response.status, response.read(MAX_STATUS_BYTES)
    except (OSError, http.client.HTTPException):
        return 0, {}
    finally:
        connection.close()
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        body = None
    return status, body if isinstance(body, dict) else {}


def server_text(body: dict) -> str:
    error = body.get("error")
    text = error.get("message") if isinstance(error, dict) else None
    if not isinstance(text, str):
        return "The server refused this computer."
    return "".join(mark for mark in text[:300] if mark.isprintable())


def drop_pending(root: Path, endpoint) -> None:
    path = pending_file(root, endpoint)
    with contextlib.suppress(FileNotFoundError):
        path.unlink()  # the only other removal: the key that this setup made and no longer needs


def keep_key(root: Path, endpoint, host: str, key: str, body: dict) -> str:
    """Save the allowed key once for each workspace. Returns the tenant to listen in."""
    uuid = listener_module().UUID
    agent, ids = body.get("agent_id"), body.get("workspace_ids")
    if not isinstance(ids, list) or not all(
        isinstance(value, str) and re.fullmatch(uuid, value) for value in [agent, *ids]
    ):
        raise refuse(BAD_ANSWER, NOTHING_SAVED)
    if not ids:
        raise Refusal(MESSAGES_OFF)
    for workspace in ids:
        save_enrollment(root, endpoint, host, f"{workspace}/{agent}", key)
    drop_pending(root, endpoint)
    chosen = body.get("listen_workspace_id")
    return f"{chosen if chosen in ids else ids[0]}/{agent}"


def add_workspace(root: Path, endpoint, host: str, tenant: str) -> bool:
    """Make the folder of a new workspace from the saved key of the same agent. No new key."""
    workspace, _, agent = tenant.partition("/")
    listener = listener_module()
    for other in saved_tenants(root, endpoint):
        if not other.endswith("/" + agent):
            continue
        key = saved_key(listener.enrollment_path(root, endpoint, other) / "listener.key")
        if key is None:
            continue
        status, body = ask_key_status(endpoint, key, SETUP_FIRST_CALL_SECONDS)
        ids = body.get("workspace_ids")
        if (
            status == HTTPStatus.OK
            and body.get("state") == "active"
            and body.get("agent_id") == agent
            and isinstance(ids, list)
            and workspace in ids
        ):
            save_enrollment(root, endpoint, host, tenant, key)
            return True
        break  # one call: an agent's saved tenants share one key, and the hook is timed
    return False


def usable_tenant(root: Path, endpoint, host: str, tenant: str | None) -> str | None:
    """The tenant to listen in with no setup. "" when several are saved and none was named.
    None when a setup is needed."""
    saved = saved_tenants(root, endpoint)
    if tenant:
        return tenant if tenant in saved or add_workspace(root, endpoint, host, tenant) else None
    if len(saved) == 1:
        return saved[0]
    return "" if saved else None


def begin_setup(root: Path, endpoint, host: str) -> dict | None:
    """The first half of a setup: the key that waits, and what to show and send.

    With a key that the person has allowed already, it saves it and returns the tenant ("listen
    again"). None when this server cannot do a setup now: switch off, old server or no answer.
    """
    path = pending_file(root, endpoint)
    key = saved_key(path)
    status, body = 0, {}
    if key is not None:
        status, body = ask_key_status(endpoint, key, SETUP_FIRST_CALL_SECONDS)
        if status == HTTPStatus.OK and body.get("state") == "active":
            return {"state": "active", "tenant": keep_key(root, endpoint, host, key, body)}
        if status == HTTPStatus.OK and body.get("state") == "ended":
            drop_pending(root, endpoint)
            key = None
    new = key is None
    if new:
        key = f"acl_{secrets.token_urlsafe(6)}_{secrets.token_urlsafe(32)}"
        status, body = ask_key_status(endpoint, key, SETUP_FIRST_CALL_SECONDS)
    if status == HTTPStatus.FORBIDDEN:
        raise Refusal(server_text(body))
    if status not in (HTTPStatus.OK, HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS):
        return None
    private_path(root, path.parent)
    if new:
        write_private(path, key.encode())
    else:
        os.utime(path)  # the Claude Code guard takes a key of the last 10 minutes only
    digest = hashlib.sha256(key.encode()).hexdigest()
    mark = f"{digest[:4]}-{digest[4:8]}".upper()
    return {
        "state": "waiting",
        "asked": status == HTTPStatus.OK and body.get("state") == "waiting",
        "lines": [SETUP_OPEN.format(origin=endpoint.origin, mark=mark), SETUP_MARK_WARNING],
        "values": {"prefix": key[4:12], "digest": digest, "app": host},
    }


def setup_values(root: Path, endpoint, host: str) -> dict | None:
    """The only arguments `setup_request` may have now: those of a key of the last 10 minutes."""
    path = pending_file(root, endpoint)
    key = saved_key(path)
    if key is None or time.time() - path.stat().st_mtime >= SETUP_SECONDS:
        return None
    return {"prefix": key[4:12], "digest": hashlib.sha256(key.encode()).hexdigest(), "app": host}


def finish_setup(
    root: Path, endpoint, host: str, stopped=lambda: False, *, sleep=None, clock=None
) -> str | None:
    """Wait for the person's mark press. The tenant to listen in; None when `stopped()`."""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    key = saved_key(pending_file(root, endpoint))
    if key is None:
        raise refuse("No setup is waiting.", SETUP_AGAIN)
    end = clock() + SETUP_SECONDS + SETUP_GRACE_SECONDS
    while not stopped():
        status, body = ask_key_status(endpoint, key, SETUP_CALL_SECONDS)
        if status == HTTPStatus.OK and body.get("state") == "active":
            return keep_key(root, endpoint, host, key, body)
        if status == HTTPStatus.OK and body.get("state") == "ended":
            drop_pending(root, endpoint)
            raise Refusal(SETUP_ENDED.get(str(body.get("reason")), SETUP_ENDED_OTHER))
        if status == HTTPStatus.FORBIDDEN:
            raise Refusal(server_text(body))
        if status == HTTPStatus.NOT_FOUND:
            raise Refusal(SETUP_OFF)
        # 401 means that the app has not asked yet: ask again.
        resume = clock() + (
            SETUP_BUSY_SECONDS if status == HTTPStatus.TOO_MANY_REQUESTS else SETUP_STEP_SECONDS
        )
        if resume >= end:
            drop_pending(root, endpoint)
            raise Refusal(SETUP_ENDED["time"])
        while clock() < resume and not stopped():
            sleep(min(1.0, resume - clock()))
    return None


# live wake (Hermes Agent)
#
# Hermes keeps live wake off until `plugins.entries.cohorted.allow_gateway_injection` is true in
# its config. This edits the text of config.yaml, because the standard library cannot read or
# write YAML without dropping the comments. It edits only a plain block mapping.

_KEY_NAME = r"""("[^"\\]*"|'[^']*'|[^\s#:'"&*!|>{}\[\],%@`?-][^:#]*?)"""
_KEY = re.compile(rf"( *){_KEY_NAME} *:((?: .*)?)$")
_VALUE = re.compile(r"""\s*("[^"\\]*"|'[^']*'|[A-Za-z0-9_.+-]+)(\s+#.*)?$""")
_EMPTY = re.compile(r"\s*(#.*)?$")
_EMPTY_BRACES = re.compile(r"\s*\{\s*\}(\s+#.*)?$")
_NOT_PLAIN = re.compile(r"(?:^|[\s:,\[{])[&*!]\S|<<\s*:")
# A quoted value that does not close on its line runs on: its next lines are text, not keys.
_OPEN_QUOTE = re.compile(r""":\s+(?:"[^"]*|'[^']*)$""")
_ODD_TEXT = re.compile("[\r\t\0\ufeff]")
_LINES = re.compile(r".*\n|.+")


def pad_of(line: str) -> int | None:
    """The indent of a line that holds content; None for a blank or comment line."""
    body = line.lstrip(" ")
    return None if not body.strip() or body.startswith("#") else len(line) - len(body)


def mapping(
    lines: list[str], start: int, stop: int, parent: int, lists: bool = False
) -> tuple[int | None, dict[str, list[tuple[int, str]]], int]:
    """The block mapping in lines[start:stop]: its indent, its keys and its last content line.

    Each key maps to a list of (line number, text after the colon)."""
    indent, found, last, state = None, {}, -1, "no"
    for index in range(start, stop):
        pad = pad_of(lines[index])
        if pad is None:
            continue
        if indent is None:
            if pad <= parent or (parent < 0 and pad):
                raise Unsure
            indent = pad
        last = index
        if pad > indent:
            state = "no" if state == "maybe" else state
            continue
        if lists and pad == indent and lines[index].lstrip().startswith("- "):
            if state == "no":
                raise Unsure
            state = "list"  # a block list at its key's indent belongs to the key above it
            continue
        parsed = _KEY.match(lines[index].rstrip("\n"))
        if pad < indent or parsed is None:
            raise Unsure
        key = parsed[2].rstrip()
        found.setdefault(key[1:-1] if key[0] in "\"'" else key, []).append((index, parsed[3]))
        state = "maybe" if _EMPTY.match(parsed[3]) else "no"
    return indent, found, last


def block_end(lines: list[str], index: int, indent: int) -> int:
    """The first line after `index` that holds content at `indent` or less."""
    for later in range(index + 1, len(lines)):
        pad = pad_of(lines[later])
        if pad is not None and pad <= indent:
            return later
    return len(lines)


def live_lines(depth: int, base: int, step: int) -> list[str]:
    """The lines that add LIVE_PATH[depth:] as nested keys, the first one at indent `base`."""
    return [
        f"{' ' * (base + step * k)}{part}{': true' if part == LIVE_PATH[-1] else ':'}\n"
        for k, part in enumerate(LIVE_PATH[depth:])
    ]


def live_wake_edit(text: str) -> tuple[int, int, list[str]] | None:
    """The one change that turns live wake on: (first line, lines it replaces, lines put there).

    None means it is on already. Raises Unsure for any text that is not a plain block mapping:
    tabs, braces, anchors, a repeated key, more than one document.
    """
    if _ODD_TEXT.search(text):
        raise Unsure
    lines = _LINES.findall(text)
    step = next((pad for pad in map(pad_of, lines) if pad), 2)
    start, stop, parent = 0, len(lines), -1
    for depth, name in enumerate(LIVE_PATH):
        indent, found, last = mapping(lines, start, stop, parent, lists=True)
        hits = found.get(name, [])
        if len(hits) > 1:
            raise Unsure
        if not hits:
            base = indent if indent is not None else (parent + step if parent >= 0 else 0)
            after = len(lines) if depth == 0 else (last + 1 if last >= 0 else start)
            return after, 0, live_lines(depth, base, step)
        index, rest = hits[0]
        if name == LIVE_PATH[-1]:
            value = _VALUE.match(rest)
            if value is None:
                raise Unsure
            if value[1] == "true":
                return None
            head = lines[index].rstrip("\n")
            return index, 1, [head[: len(head) - len(rest)] + " true" + (value[2] or "") + "\n"]
        stop = block_end(lines, index, indent)
        if stop < len(lines) and pad_of(lines[stop]) == indent and lines[stop].lstrip()[:2] == "- ":
            raise Unsure  # a list flush with this key is its value: no keys can go below it
        braces = _EMPTY_BRACES.match(rest)
        if braces:  # `{}` is an empty block: Hermes writes it. Children below it would be bad YAML.
            if any(pad_of(line) is not None for line in lines[index + 1 : stop]):
                raise Unsure
            head = lines[index].rstrip("\n")[: len(lines[index].rstrip("\n")) - len(rest)]
            return (
                index,
                1,
                [f"{head}{braces[1] or ''}\n", *live_lines(depth + 1, indent + step, step)],
            )
        if not _EMPTY.match(rest):
            raise Unsure
        start, parent = index + 1, indent
        if depth == 0 and any(
            _NOT_PLAIN.search(line) or _OPEN_QUOTE.search(line.split(" #")[0].rstrip())
            for line in lines[start:stop]
        ):
            raise Unsure
    raise Unsure  # not reached: the last name always ends the loop above


def tool_edit(text: str) -> tuple[int, int, list[str]] | None:  # noqa: PLR0912 (one walk)
    """Add `setup_request` to the `tools.include` list of the cohorted connection.

    None means it is there, or there is no such list (then every tool is allowed). Raises Unsure
    for a list that is not a plain block list.
    """
    if _ODD_TEXT.search(text):
        raise Unsure
    lines = _LINES.findall(text)
    start, stop, parent = 0, len(lines), -1
    for name in INCLUDE_PATH:
        indent, found, _ = mapping(lines, start, stop, parent, lists=True)
        hits = found.get(name, [])
        if not hits:
            return None
        if len(hits) > 1:
            raise Unsure
        index, rest = hits[0]
        if not _EMPTY.match(rest):
            raise Unsure
        if name != INCLUDE_PATH[-1]:
            start, stop, parent = index + 1, block_end(lines, index, indent), indent
    item_pad, last = None, None
    for later in range(index + 1, len(lines)):
        pad = pad_of(lines[later])
        if pad is None:
            continue
        body = lines[later].strip()
        if pad < indent or not body.startswith("- "):
            if pad > indent:
                raise Unsure
            break
        if item_pad is not None and pad != item_pad:
            raise Unsure
        if body[2:].split(" #")[0].strip().strip("\"'") == SETUP_TOOL:
            return None
        item_pad, last = pad, later
    if last is None:
        raise Unsure
    return last + 1, 0, [f"{' ' * item_pad}- {SETUP_TOOL}\n"]


def apply_edit(text: str, edit: tuple[int, int, list[str]]) -> str:
    position, removed, added = edit
    lines = _LINES.findall(text)
    if position and not lines[position - 1].endswith("\n"):
        lines[position - 1] += "\n"
    return "".join(lines[:position] + added + lines[position + removed :])


def read_config(path: Path) -> tuple[str, int]:
    """The config text and its permission bits. It must be a plain file that you own."""
    try:
        descriptor = os.open(path, os.O_RDONLY | NOFOLLOW | NONBLOCK | BINARY)
    except OSError:
        raise refuse(BAD_CONFIG) from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not listener_module().owned(info):
            raise refuse(BAD_CONFIG)
        if info.st_size >= MAX_CONFIG_BYTES:
            raise refuse(BAD_CONFIG)
        data = stream.read(MAX_CONFIG_BYTES)
    try:
        return data.decode("utf-8"), stat.S_IMODE(info.st_mode)
    except UnicodeDecodeError:
        raise refuse(BAD_CONFIG) from None


def config_edits(text: str) -> list[tuple[int, int, list[str]]]:
    return [edit for edit in (live_wake_edit(text), tool_edit(text)) if edit is not None]


def reads_as_on(path: Path) -> bool:
    try:
        return not config_edits(read_config(path)[0])
    except (Refusal, Unsure):
        return False


def live_wake_next(hermes: Path, named: bool) -> list[str]:
    prefix = env_prefix(hermes) if named else ""
    return [
        RUN_THESE,
        f"{prefix}hermes config get {LIVE_FLAG}",
        f"{prefix}hermes gateway restart",
    ]


def uses_other_profile(home: Path) -> bool:
    """Whether `hermes profile use` made a profile the one that Hermes reads in this home."""
    marker = home / "active_profile"
    try:
        name = marker.read_text(encoding="utf-8")[:200].strip() if marker.is_file() else ""
    except (OSError, UnicodeDecodeError):
        return False
    return name not in ("", "default")


def confirm(question: str) -> bool:
    try:
        return input(question).strip().lower() == "y"
    except EOFError:
        return False


def live_wake(host: str, hermes_option: str | None) -> None:
    if host != "hermes":
        raise refuse(NOT_HERMES)
    if not sys.stdin.isatty():
        raise refuse(LIVE_NO_TERMINAL)
    config = hermes_home(hermes_option) / "config.yaml"
    named = hermes_option is not None or "HERMES_HOME" in os.environ
    if not named and uses_other_profile(config.parent):
        raise refuse(OTHER_PROFILE)
    last_lines = live_wake_next(config.parent, named)
    text, mode = read_config(config)
    try:
        edits = config_edits(text)
    except Unsure:
        by_hand = [
            f"Add these lines to {config}. Join them with a plugins: block that is there already.",
            "plugins:",
            "  entries:",
            "    cohorted:",
            "      allow_gateway_injection: true",
            f"Or run: hermes config set {LIVE_FLAG} true",
            f"Also add {SETUP_TOOL} to mcp_servers.cohorted.tools.include, if that list is there.",
        ]
        raise Refusal("\n".join([UNSURE, *by_hand, *last_lines])) from None
    if not edits:
        print("\n".join([ALREADY_ON, *last_lines]))
        return
    print(f"File: {config}")
    old_lines = _LINES.findall(text)
    updated = text
    # From the bottom up, so that an earlier edit keeps its line number.
    for position, removed, added in sorted(edits, key=lambda edit: edit[0], reverse=True):
        if added[-1].strip() == f"- {SETUP_TOOL}":
            print(f"This adds {SETUP_TOOL} to mcp_servers.cohorted.tools.include:")
        else:
            print(f"This sets {LIVE_FLAG} to true:")
        old = old_lines[position : position + removed]
        print(
            "\n".join(
                [f"- {line.rstrip()}" for line in old] + [f"+ {line.rstrip()}" for line in added]
            )
        )
        updated = apply_edit(updated, (position, removed, added))
    print("A copy of the file is saved first.")
    if not confirm("Change this file? [y/N] "):
        print(NOTHING_CHANGED)
        return
    # The file may have changed while the question was open: write nothing over a newer file.
    if read_config(config) != (text, mode):
        raise refuse(CHANGED_MEANWHILE)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = config.with_name(f"{config.name}.cohorted-backup-{stamp}")
    if os.path.lexists(backup):
        raise refuse(BACKUP_EXISTS)
    write_private(backup, text.encode(), mode)
    write_private(config, updated.encode(), mode)
    if not reads_as_on(config):
        write_private(config, text.encode(), mode)
        raise refuse(NOT_CONFIRMED, f"Your copy: {backup}")
    print(f"Done. Live wake is on in {config}")
    print(f"A copy of the old file: {backup}")
    print("\n".join(last_lines))


def say(*lines: str) -> None:
    for line in lines:
        print(line, file=sys.stderr)


def main(argv: list[str]) -> int:
    """Run one command. Every failure ends here, with a fixed message and no traceback."""
    state: dict = {}
    if WINDOWS:  # a console that is not UTF-8 must not stop a message that holds a path
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    try:
        parsed = parse(argv)
        if parsed is None:
            say(USAGE)
            return 2
        command, first, second, hermes_option = parsed
        host = detect_host(Path(__file__).resolve().parents[1])
        if hermes_option is not None and host != "hermes":
            say(USAGE)
            return 2
        if command == "install-package":
            install(first, second, host, hermes_option, state)
        elif command == "live-wake":
            live_wake(host, hermes_option)
        else:
            save_key(first, second, host, hermes_option)
    except Refusal as refusal:
        say(str(refusal))
        return 1
    except getpass.GetPassWarning:
        say(f"{NO_HIDDEN_INPUT} {NOTHING_SAVED}")
        return 1
    except BaseException as error:  # no traceback and no exception text, Ctrl-C included
        stopped = isinstance(error, KeyboardInterrupt)
        say("", "Stopped." if stopped else "The setup did not finish.")
        say(*where_the_copies_are(state))
        say("Run the same line again.")
        return 130 if stopped else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
