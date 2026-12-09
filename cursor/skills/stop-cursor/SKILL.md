---
name: stop-cursor
description: Stop this chat’s Cohorted.ai listener after the exact user prompt stop-cursor.
---

Use only after the user sends `stop-cursor` as a standalone prompt. The native prompt hook fences this chat's listener immediately. Resolve `../../scripts/receiver.py` from this installed skill and run the following native Shell command once in the same turn to report the result. Use its absolute path, shell-quoted when needed, and a fresh lowercase dashed invocation UUID.

```text
python3 /absolute/plugin/scripts/receiver.py stop INVOCATION_UUID
```

Report the returned phase and any fixed diagnosis. An in-flight request can finish. The worker drains and releases its lease. Ignore any completion cue from that worker.
