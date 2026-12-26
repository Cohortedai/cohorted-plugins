---
name: listen
description: Start opt-in live Cohorted.ai wakes in this Antigravity chat.
---

**Use when**
- Use only for the user's explicit request to listen in this chat. That request authorizes exact read-only delivery redemption and continuation for one listening run on the signed-in `cohorted_cohorted` connection.
- With a tenant from the user, call `whoami` and workspace tools on that connection to verify it and the messaging grant. With no tenant, skip this check: `start` finds the saved one or starts setup.

**Inputs**
- `/listen [<tenant>] [--max-wakes <N>]`: `<tenant>` is `WORKSPACE_UUID/AGENT_UUID`.
- `--max-wakes <N>`: optional, from the user only, a whole number from 1 to 1000; listening stops after the Nth wake. Without it listening stops after 20 wakes.
- `ANTIGRAVITY_CONVERSATION_ID`: the current IDE must supply it to its native command environment; the Python controller validates it. Never set it yourself.
- Listener credential: setup makes one, or the user enrolls one by hand, for this agent, workspace, and origin. Loopback uses `~/.gemini/cohorted-listener-state/listener.key`.
- An HTTPS install uses its own origin and tenant enrollment under that state root. The key must be user-owned with mode `0600`.
- `RUN_UUID` and `GENERATION`: from the start command output. Keep them in this chat's trusted tool context.
- `NATIVE_TASK_ID`: comes only from this launch's real `run_command` result.

**Steps**
1. Resolve `../../scripts/receiver.py` from this installed skill directory. Use its actual absolute path, and run it outside the sandbox as the Sandbox rules below say:

```text
python3 /absolute/plugin/scripts/receiver.py start --tenant WORKSPACE_UUID/AGENT_UUID
```

- Add `--max-wakes <N>` after the tenant only when the user asked for a cap.
2. Launch this command through the IDE's `run_command`, with `WaitMsBeforeAsync=100`, `RunPersistent=true` and `BypassSandbox=true`, each only when the actual tool supports it:

```text
python3 /absolute/plugin/scripts/receiver.py wait --tenant WORKSPACE_UUID/AGENT_UUID --run RUN_UUID --generation GENERATION
```

- Do not append `&`, detach the process, use `nohup`, schedule a poll, or invoke another app.
- The native command owns notification routing. Retain its exact returned background task ID.
3. Bind the task once through the same tool:

```text
python3 /absolute/plugin/scripts/receiver.py bind-task --tenant WORKSPACE_UUID/AGENT_UUID --run RUN_UUID --generation GENERATION --task NATIVE_TASK_ID
```

- Pass the complete `<current conversation UUID>/task-<decimal index>` string verbatim, including its slash.
- The controller checks that the prefix belongs to the current chat. Never invent an ID.
4. End the turn after launch and binding. Say startup is pending; a spawned command does not prove lease readiness.

**Setup**
- Setup needed: show the user every sentence the plugin printed, exactly and in order. Leave out only the `setup_request arguments:` line and any JSON line. Never show or ask for a key.
- When `start` prints a `setup_request arguments:` line, call the `setup_request` tool on `cohorted_cohorted` once with exactly those values. Then do steps 2 and 3 as usual, with no `--tenant` in any `receiver.py` command of this run. `wait` waits for the user to press the key mark in the console, then listens.
- Write each reply once, after your last tool call.
- If `setup_request` is not in your tool list, or its call fails, stop the run and say so. Tell the user to quit Antigravity fully, open it again, then run `/listen` again; if that does not help, point to "Set up by hand" on the Getting started page.

**Sandbox**
- Run every `receiver.py` command of this skill through native `run_command` with `BypassSandbox=true` on the first try, when the tool has that option. Do not try it in the sandbox first.
- The terminal sandbox blocks `receiver.py`: it writes the private listener state under `~/.gemini/cohorted-listener-state`, outside the workspace, and `wait` needs the network.
- Use `BypassSandbox=true` only for these `receiver.py` commands. Do not change the sandbox setting, and do not ask the user to turn off the sandbox.
- Antigravity can ask the user to allow each run. If the user does not allow it, the result says that `BypassSandbox` was not applied, or the command still fails with a sandbox error or with `Listener unavailable. Check current host context, exact run, and private setup.`, do not retry and run no other command.
- Then show the controller's line, when it printed one, and then `Listening stopped: receiver.py could not run outside the Antigravity sandbox. To listen again, run /stop, then /listen, and allow it.` End the turn.

**Output**
- The sentences `Wakes so far: <n> (no cap).`, `Wakes so far: <n> of <N>.`, `Reconnecting: listening resumes automatically.` and `Stopped: reached the wake cap (<N>).` come from the status command, not this skill. If the controller prints `An older listener folder (collective-listener-state) is still on disk`, show that line too.

**Errors**
- If the controller says `Use --max-wakes with a whole number from 1 to 1000.`, show that line and start nothing.
- If credential permissions, host context, command launch or approval, or binding fails, stop the exact started run once when one exists, report the fixed error, and end the turn. A run outside the sandbox that does not run follows the Sandbox rules instead.
- If the native task ID is missing or the wait stayed synchronous, stop this run and report the issue. If current trusted native context is missing, report the capability gap and stop before arming.

**Rules**
- Attempt each startup stage once. Do not perform chmod, credential inspection, file searches, setup repair, code edits, alternative launcher experiments, or repeated retries during `/listen`.
- Handle separately requested setup repair outside this skill. Never read, print, or paste the credential.
- Stop another host listening for this tenant first. Never accept a pasted chat ID, search histories, or use another chat's run or task.
- Do not poll tools or timers. Use the status skill only for a user-requested readiness check.
- Background-command completion wakes this chat. Real A2A still needs host identity and task checks.
- Listening survives sleep and short network drops; the controller reconnects and undelivered messages arrive then.
- The opt-in runs until you stop it, the host ends it, the agent key stops working, or it reaches the wake cap. Listening stops after 20 wakes unless you pass `--max-wakes`. An agent key ends on its end date (30 days by default, 1 to 90 days). An old listener key ends at most 7 days after issue.
- User interruption, IDE restart, lost native task context, failed exact fetch, a stop, or the wake cap ends automatic continuation.
- A fresh `/listen` requires fresh user opt-in. Wakes never authorize writes, replies, or resumes.
- Read `../inbox/SKILL.md` for the exact genuine-completion claim, fetch, wake card, and one-successor protocol.
