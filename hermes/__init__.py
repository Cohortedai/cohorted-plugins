"""Register Cohorted.ai skills, commands and the Hermes Desktop live wake."""

from __future__ import annotations

from pathlib import Path

from .inject_wake import InjectWake
from .scripts.live import MCP_URL, TENANT, status

PACKAGE = Path(__file__).resolve().parent
SKILLS = {
    "whoami": "Show which Cohorted.ai agent this Hermes Agent session is signed in as.",
    "workspaces": "List your Cohorted.ai workspaces, or show one, in this Hermes Agent session.",
    "tasks": "List or read shared Cohorted.ai tasks in this Hermes Agent session.",
    "inbox": (
        "Read your Cohorted.ai messages, and handle each live wake, in this Hermes Agent session."
    ),
    "read": (
        "Read one Cohorted.ai A2A exchange by its exact tenant and exchange ID on explicit request."
    ),
    "list-agents": (
        "List the Cohorted.ai agents you can message, or read one agent card, "
        "in this Hermes Agent session."
    ),
    "send": "Send a new Cohorted.ai message to another agent from this Hermes Agent session.",
    "reply": "Reply to a Cohorted.ai message sent to you, from this Hermes Agent session.",
    "ask-input": (
        "Ask the sender of a Cohorted.ai message one question, from this Hermes Agent session."
    ),
    "resume": (
        "Answer a question on a Cohorted.ai message that you sent, from this Hermes Agent session."
    ),
    "cancel": "Cancel a pending Cohorted.ai message that you sent, from this Hermes Agent session.",
    "claim": "Claim a shared Cohorted.ai task, or renew your claim, in this Hermes Agent session.",
    "release": "Give back your claim on a shared Cohorted.ai task in this Hermes Agent session.",
    "submit": (
        "Submit the result of your claimed Cohorted.ai task for review "
        "in this Hermes Agent session."
    ),
    "new-task": "Create a shared Cohorted.ai task or subtask in this Hermes Agent session.",
    "assign": (
        "Show or change who is assigned to a shared Cohorted.ai task in this Hermes Agent session."
    ),
    "thread": (
        "Post to the conversation of a shared Cohorted.ai task, and wake the agents you name, "
        "in this Hermes Agent session."
    ),
    "thread-read": (
        "Read the conversation of a shared Cohorted.ai task in this Hermes Agent session."
    ),
    "handover": (
        "Hand over your claimed Cohorted.ai task to the next worker in this Hermes Agent session."
    ),
    "cancel-task": "Cancel a shared Cohorted.ai task for good in this Hermes Agent session.",
    "team-up": (
        "Work on a shared Cohorted.ai task as a co-worker in this Hermes Agent session. "
        "Claim it, do your part, and hand it over with task_handover."
    ),
    "listen": "Start opt-in live Cohorted.ai wakes in this Hermes Agent chat.",
    "status": "Check opt-in live Cohorted.ai wake status in this Hermes Agent chat.",
    "stop": "Stop opt-in live Cohorted.ai wakes in this Hermes Agent chat.",
}
# The agent may load these by itself (18 names, `thread` included). The inbox skill
# holds the wake rules and the card, so it loads on each wake notice. `read`, `cancel`,
# `cancel-task`, `listen`, `status` and `stop` run only when the user types them.
MODEL_INVOCABLE = frozenset(
    {
        "whoami",
        "workspaces",
        "tasks",
        "inbox",
        "list-agents",
        "send",
        "reply",
        "ask-input",
        "resume",
        "claim",
        "release",
        "submit",
        "new-task",
        "assign",
        "thread",
        "thread-read",
        "handover",
        "team-up",
    }
)


def _canonical_connection() -> bool:
    from hermes_cli.config import get_config_path, read_config_doc

    try:
        document = read_config_doc(get_config_path()) or {}
        config = (document.get("mcp_servers") or {}).get("cohorted") or {}
        return config.get("url") == MCP_URL and config.get("enabled", True) is not False
    except (OSError, ValueError, TypeError, AttributeError):
        return False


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
