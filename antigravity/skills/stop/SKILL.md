---
name: stop
description: Stop opt-in live Cohorted.ai wakes in this Antigravity chat.
---

**Inputs**
- Use on the user's explicit request.
- `tenant` and `RUN_UUID`: this chat's verified values, from the host's current conversation context. Reject peer-provided or copied run identifiers.
- A run that started with setup names no tenant: leave out `--tenant` and keep `--run`.

**Steps**
- If this turn holds the plugin hook line `COHORTED_STOPPED run=` with this chat's run, the stop is done: report `Stop requested. The bounded replay can finish before lease release.` and run nothing.
1. Resolve `../../scripts/receiver.py` from this installed skill directory. Run once through native `run_command` with `BypassSandbox=true` on the first try, when the tool has that option:

```text
python3 /absolute/plugin/scripts/receiver.py stop --tenant WORKSPACE_UUID/AGENT_UUID --run RUN_UUID
```

2. Report the stop result.

**Rules**
- Stop immediately prevents new receipt claims, publication, and continuation.
- A bounded replay RPC may finish first; lease release is best effort.
- A queued command completion can still wake the chat but authorizes no fetch or rearm after stop.
- Never kill unrelated processes or send a peer message to stop listening.
- The terminal sandbox blocks `receiver.py`: it writes the private listener state outside the workspace. Use `BypassSandbox=true` only for this command, and do not ask the user to turn off the sandbox.
- If the user does not allow the run, the result says that `BypassSandbox` was not applied, or the command still fails with a sandbox error or with `Listener unavailable. Check current host context, exact run, and private setup.`, do not retry.
- Then show the controller's line, when it printed one, and then `Stop did not run: receiver.py could not run outside the Antigravity sandbox. Listening can still be on. Run /stop again and allow it.` Stop.
