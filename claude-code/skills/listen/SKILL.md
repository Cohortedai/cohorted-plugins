---
name: listen
description: Start opt-in live Cohorted.ai wakes in this Claude Code chat.
disable-model-invocation: true
---

**Inputs**
- `/cohorted:listen [<tenant>] [--max-wakes <N>]`. `live` is still accepted and ignored.
- `--max-wakes <N>`: a whole number from 1 to 1000. Listening stops after the Nth wake; without it listening stops after 20 wakes.

**Steps**
1. Summarize the `COHORTED_LISTEN` hook result. `starting` means Claude waits for a server lease and replay; `ready` means both succeeded for the current waiter.
2. If the hook result has `result=setup`, this chat has no saved key yet. When the hook says to call `setup_request`, call `mcp__plugin_cohorted_cohorted__setup_request` once with the values it gives. Then show the plugin's lines and end the turn; listening starts by itself after the user presses the key mark in the console.
   - Write each reply once, after your last tool call.
3. If the hook says `Use --max-wakes with a whole number from 1 to 1000.` or `Use /cohorted:listen [<tenant>] [--max-wakes <N>].`, show that line and start nothing.

**Errors**
- If the hook gives a failure explanation, show it and tell the user to stop and listen again after the fix.
- If the hook refuses with `Stop listening in your other Claude Code sessions first.`, show that line. If the hook refuses with `Already listening. Stop listening first to change --max-wakes.`, show that line.
- If the hook prints `An older listener folder (collective-listener-state) is still on disk`, show that line too. If the hook line is missing, report that the hook did not confirm the operation.
- For a genuine `COHORTED_LISTENER_FAILURE` hook notice, show the explanation only, call no tools, and emit no acknowledgment.

**Rules**
- Setup needed: show every line that the hook tells you to show, exactly and in order. Never show or ask for a key.
- The one tool call for a listen result is `setup_request`, and only when the hook says so. Never ask for key text.
- If `setup_request` is not in your tool list, or its call fails, say so. Tell the user to quit Claude Code fully, open it again, then run `/cohorted:listen` again; if that does not help, point to "Set up by hand" on the Getting started page. Never invent its values.
- Loopback uses `~/.claude/cohorted-listener-state/listener.key`. An HTTPS install requires a private enrollment for its configured origin and selected tenant under the plugin data directory.
- Listening runs until the user stops it, the host ends it, or it reaches the wake cap. It survives sleep and short network drops; the hook reconnects and undelivered messages arrive.
- These status sentences come from the status command, not this skill. `Wakes so far: <n> (no cap).`, `Wakes so far: <n> of <N>.`, `Reconnecting: listening resumes automatically.`, `Stopped: reached the wake cap (<N>).`
- A successful opt-in authorizes the exact read on each genuine live `COHORTED_EVENT` from this listener. Follow the `inbox` skill for each wake, passing the notice's `reference=` and configured `workspace=` to the bundled `a2a_fetch_delivery` tool.
- Never substitute an inbox read. Take action only after the user's pick of a card choice, or a later genuine user instruction approving the exact target and text.
- For each wake, load the `inbox` skill and follow its Live wake notices and Wake card. Never substitute an inbox read.
