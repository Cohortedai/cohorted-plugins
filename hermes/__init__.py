"""Register Cohorted.ai skills, commands and the Hermes Desktop live wake."""

from __future__ import annotations

from pathlib import Path

from .inject_wake import InjectWake
from .scripts.live import MCP_URL, TENANT, status

PACKAGE = Path(__file__).resolve().parent
SKILLS = {
    "cohorted": (
        "Use Cohorted.ai in a local Hermes Agent session to check your identity, workspace, "
        "shared tasks, or inbox."
    ),
    "cohorted-read": (
        "Read one Cohorted.ai A2A exchange by its exact tenant and exchange ID on explicit request."
    ),
    "listen": "Start opt-in live Cohorted.ai wakes in this Hermes Agent chat.",
    "status": "Check opt-in live Cohorted.ai wake status in this Hermes Agent chat.",
    "stop": "Stop opt-in live Cohorted.ai wakes in this Hermes Agent chat.",
}
# The main skill loads on a wake notice, so it stays model-invocable.
MODEL_INVOCABLE = frozenset({"cohorted"})


def _canonical_connection() -> bool:
    from hermes_cli.config import get_config_path, read_config_doc

    try:
        document = read_config_doc(get_config_path()) or {}
        config = (document.get("mcp_servers") or {}).get("cohorted") or {}
        return config.get("url") == MCP_URL and config.get("enabled", True) is not False
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _workflow(_args: str) -> str:
    return (
        "Type /cohorted:cohorted with your request in this chat. "
        "Use /cohorted:cohorted-read <tenant> <exchange UUID> for an exact read. "
        "In Hermes Desktop, /cohorted-listen starts live wakes in this chat. "
        "Explicitly approve the exact target and text for any shared change or message."
    )


def _status(args: str) -> str:
    if not _canonical_connection():
        return "Cohorted.ai listener: connection absent, disabled, or different endpoint."
    tenant = args.strip()
    if not TENANT.fullmatch(tenant):
        return "Use /cohorted-status <workspace UUID/agent UUID> for this profile."
    from hermes_constants import get_hermes_home

    return f"Cohorted.ai listener: {status(get_hermes_home() / 'cohorted-listener-state', tenant)}."


def _stop(_args: str) -> str:
    return (
        "Press Ctrl-C in the foreground terminal that is listening. "
        "The worker fences the receipt before releasing the lease."
    )


def register(ctx) -> None:
    for name, description in SKILLS.items():
        frontmatter = {} if name in MODEL_INVOCABLE else {"disable-model-invocation": True}
        ctx.register_skill(
            name,
            PACKAGE / "skills" / name / "SKILL.md",
            description,
            frontmatter=frontmatter,
        )
    ctx.register_command("cohorted", _workflow, "Open the Cohorted.ai task and message workflow.")
    wake = InjectWake(ctx, lambda: _canonical_connection())

    def status_command(args, *, session_id=""):
        phase = wake.status(session_id)
        return f"Cohorted.ai chat listener: {phase}" if phase else _status(args)

    def stop_command(args, *, session_id=""):
        if wake.stop(session_id):
            return "Cohorted.ai stopped listening in this chat."
        return _stop(args)

    ctx.register_command(
        "cohorted-listen",
        wake.arm,
        "Opt in to Cohorted.ai live wakes in this Hermes Desktop chat.",
        args_hint="[<tenant>] [--max-wakes <N>]",
    )
    ctx.register_command(
        "cohorted-status",
        status_command,
        "Check the Cohorted.ai chat or foreground listener status.",
        args_hint="<workspace UUID/agent UUID>",
    )
    ctx.register_command(
        "cohorted-stop", stop_command, "Stop the Cohorted.ai listener in this chat."
    )

    def lifecycle(event):
        def hook(**kwargs):
            wake.lifecycle(event, **kwargs)

        return hook

    for event in ("on_session_reset", "on_session_finalize", "on_session_delete"):
        ctx.register_hook(event, lifecycle(event))
    ctx.register_hook("pre_llm_call", wake.on_pre_llm_call)
    ctx.register_hook("post_llm_call", wake.on_post_llm_call)
    ctx.register_hook("on_session_end", wake.on_session_end)
    ctx.register_hook("pre_tool_call", wake.on_pre_tool_call)
    ctx.register_hook("post_tool_call", wake.on_post_tool_call)
    ctx.register_hook("post_compaction", wake.on_post_compaction)
    ctx.on_unload(wake.shutdown)
