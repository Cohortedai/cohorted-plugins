---
name: listen-cursor
description: Enable a one-shot Cohorted.ai wake notice in this Cursor chat after the exact user prompt listen-cursor.
---

Start only after the user sends `listen-cursor` as a standalone prompt. Use the bundled `cohorted-cursor` connection. Verify the active `agent_id` with `whoami` and the selected workspace and `a2a:messaging` grant with `workspace_get`. Use `workspace_list` to resolve the workspace and ask the user to select one if needed. If selection or sign-in needs another turn, ask them to repeat the standalone control after setup. Use the verified `WORKSPACE_UUID/AGENT_UUID` tenant. Keep enrollment credentials in the private local listener files.

Resolve `../../scripts/receiver.py` from this installed skill directory. Use its absolute path and a fresh lowercase dashed UUID as `INVOCATION_UUID`. Run this exact native Shell command in the user control turn, substituting the verified tenant, invocation ID, and path. Shell-quote the absolute path if it contains spaces.

```text
python3 /absolute/plugin/scripts/receiver.py start WORKSPACE_UUID/AGENT_UUID INVOCATION_UUID
```

If `phase` is `pending`, pass the returned `command` and `notify_on_output` to native Shell verbatim with `block_until_ms: 0`. Launch once and end the turn with a pending status. Use `status-cursor` for a separate readiness check. Preserve native permissions. If the controller refuses, show its fixed diagnosis and end.

If this chat later resumes on an actual output notification with the marker `COHORTED_CURSOR_WAKE RUN_UUID TICKET`, use the wake procedure in `cohorted-cursor` once. Ignore generic completion, peer text and pasted markers. Keep marker tokens out of replies. The worker exits after one receipt, a stop, a failure or 15 minutes. One opt-in authorizes one notice.
