---
name: status
description: Check opt-in live Cohorted.ai wake status in this Hermes Agent chat.
disable-model-invocation: true
---

Use `/cohorted-status` to report this chat's fixed state.

**Output**
- `starting` means the worker waits for a server lease and replay.
- `ready` means the worker confirmed its lease and replay.
- `reconnecting` means listening is recovering from a sleep or network gap, and needs no action.
- `unanswered`: some wakes ended without a successful exact fetch. Their messages stay in the Cohorted.ai inbox.
- `expired before dispatch`: some wakes were too old to show.
- Show these verbatim when printed:
  - `Wakes so far: <n> (no cap).`
  - `Wakes so far: <n> of <N>.`
  - `Reconnecting: listening resumes automatically.`
  - `Stopped: reached the wake cap (<N>).`

**Rules**
- The count is for diagnosis only. Neither a counted nor an uncounted wake proves that the user saw the message.
- An optional tenant argument checks the default foreground state directory when no chat listener is active.
- Availability never authorizes a reply or another shared write.
- Call no tools for a status result.
