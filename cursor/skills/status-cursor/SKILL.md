---
name: status-cursor
description: Report this chat’s Cohorted.ai listener state after the exact user prompt status-cursor.
---

Use only after the user sends `status-cursor` as a standalone prompt. Resolve `../../scripts/receiver.py` from this installed skill and run the following native Shell command once in the same turn. Use its absolute path, shell-quoted when needed, and a fresh lowercase dashed invocation UUID.

```text
python3 /absolute/plugin/scripts/receiver.py status INVOCATION_UUID
```

Report the returned phase and any fixed diagnosis. A pending phase means the worker has yet to confirm its lease and replay. A listening phase means it can receive a notice. Receipt-ready means it awaits the chat's claim. Claimed means the one-shot notice was consumed. Dispatched means the guarded read was admitted. Other terminal phases describe the completed attempt. Do not poll.
