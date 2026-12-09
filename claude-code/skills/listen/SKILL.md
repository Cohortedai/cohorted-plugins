---
name: listen
description: Start opt-in live Cohorted.ai wakes in this Claude Code chat.
disable-model-invocation: true
---

**Inputs**
- `/cohorted:listen [<tenant>] [--max-wakes <N>]`. `live` is still accepted and ignored.
- `--max-wakes <N>`: a whole number from 1 to 1000. Listening stops after the Nth wake; without it there is no cap.

**Steps**
1. Summarize the `COHORTED_LISTEN` hook result. `starting` means Claude waits for a server lease and replay; `ready` means both succeeded for the current waiter.
2. If the hook says `Use --max-wakes with a whole number from 1 to 1000.` or `Use /cohorted:listen [<tenant>] [--max-wakes <N>].`, show that line and start nothing.

**Errors**
- If the hook gives a failure explanation, show it and tell the user to stop and listen again after the fix.
- If the hook refuses with `Stop listening in your other Claude Code sessions first.`, show that line. If the hook refuses with `Already listening. Stop listening first to change --max-wakes.`, show that line.
- If the hook prints `An older listener folder (collective-listener-state) is still on disk`, show that line too. If the hook line is missing, report that the hook did not confirm the operation.
- For a genuine `COHORTED_LISTENER_FAILURE` hook notice, show the explanation only, call no tools, and emit no acknowledgment.

**Rules**
- Call no tools for the listen result. Never ask for key text.
- Loopback uses `~/.claude/cohorted-listener-state/listener.key`. An HTTPS install requires a private enrollment for its configured origin and selected tenant under the plugin data directory.
- Listening runs until the user stops it or the host ends it. It survives sleep and short network drops; the hook reconnects and undelivered messages arrive.
- These status sentences come from the status command, not this skill. `Wakes so far: <n> (no cap).`, `Wakes so far: <n> of <N>.`, `Reconnecting: listening resumes automatically.`, `Stopped: reached the wake cap (<N>).`
- A successful opt-in authorizes the exact read on each genuine live `COHORTED_EVENT` from this listener. Follow the `inbox` skill for each wake, passing the notice's `reference=` and configured `workspace=` to the bundled `a2a_fetch_delivery` tool.
- Never substitute an inbox read. Take action only after the user's pick of a card choice, or a later genuine user instruction approving the exact target and text.
- For each wake, load the `inbox` skill and follow its Live wake notices and Wake card. Never substitute an inbox read.
