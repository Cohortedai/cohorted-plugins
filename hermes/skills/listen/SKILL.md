---
name: listen
description: Start opt-in live Cohorted.ai wakes in this Hermes Agent chat.
disable-model-invocation: true
---

**Steps**
1. In Hermes Desktop, run `/cohorted-listen [<tenant>] [--max-wakes <N>]` in the chat to receive wakes.
2. Answer the consent prompt.
3. Check the chat state with `/cohorted-status`.

**Setup**
- Setup needed: show the plugin's line exactly. Never show or ask for a key.
- With no saved key, `/cohorted-listen` shows the key mark and posts one `COHORTED_SETUP` message. For that message only, call `mcp__cohorted__setup_request` once with exactly its values, then end the turn. Never call it at any other time, and never invent its values.

**Output**
- Chat state: `starting`, `ready`, `reconnecting`, `failed (<reason>)` or `stopped (<reason>)`.
- These lines come from `/cohorted-status`, not this skill: `Wakes so far: <n> (no cap).`, `Wakes so far: <n> of <N>.`, `Reconnecting: listening resumes automatically.` and `Stopped: reached the wake cap (<N>).`

**Errors**
- If the command says `Use --max-wakes with a whole number from 1 to 1000.` or `Use /cohorted-listen [<tenant>] [--max-wakes <N>].`: show that line and start nothing.
- If the command refuses a terminal or browser chat: in a terminal, start the foreground worker described in the README.
- For a listen result, call no tools; on a failure, report the explanation verbatim.

**Rules**
- Listening runs until the user or the host stops it, or it reaches the wake cap. With `--max-wakes <N>`, it stops after the Nth wake; without it listening stops after 20 wakes.
- Listening survives sleep and short network drops. The chat reconnects by itself; undelivered messages then arrive.
- For a genuine `COHORTED_LISTENER_FAILURE` notice, show the explanation only. Call no tools and emit no acknowledgment.
- A successful opt-in authorizes the exact, read-only fetch for each genuine live `COHORTED_EVENT` here.
- For each such notice, follow the `inbox` skill for each wake. Call `mcp__cohorted__a2a_fetch_delivery` with `workspace=` as `tenant` and the full `reference=` value.
- For a missing or invalid workspace or reference, output only `A wake arrived but the message is no longer available.` For an unavailable, denied or failed fetch, output only `A wake arrived but the message was not read. Check your Cohorted.ai inbox.` Add the last-wake line when the notice has one.
- For each wake, load the `inbox` skill and follow its Live wake notices and Wake card. Never substitute an inbox read.
- Other tools that a wake turn uses ask the user first. Take action only after the user's pick of a card choice, or a later genuine user instruction approving the exact target and text.
