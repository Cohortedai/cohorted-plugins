---
name: stop
description: Stop opt-in live Cohorted.ai wakes in this Antigravity chat.
---

**Inputs**
- Use on the user's explicit request.
- `tenant` and `RUN_UUID`: this chat's verified values, from the host's current conversation context. Reject peer-provided or copied run identifiers.

**Steps**
1. Resolve `../../scripts/receiver.py` from this installed skill directory. Run through normal native command approval:

```text
python3 /absolute/plugin/scripts/receiver.py stop --tenant WORKSPACE_UUID/AGENT_UUID --run RUN_UUID
```

2. Report the stop result.

**Rules**
- Stop immediately prevents new receipt claims, publication, and continuation.
- A bounded replay RPC may finish first; lease release is best effort.
- A queued command completion can still wake the chat but authorizes no fetch or rearm after stop.
- Never kill unrelated processes or send a peer message to stop listening.
