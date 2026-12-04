---
name: status
description: Check opt-in live Cohorted.ai wake status in this Claude Code chat.
disable-model-invocation: true
---

Summarize the `COHORTED_STATUS` result from the hook. If the hook line is missing, report that the hook did not confirm the operation.

**Output**
- Report any failure explanation verbatim.
- `starting` means Claude waits for a server lease and replay. `ready` means both succeeded for the waiter this status checked.
- Show these verbatim when the hook prints them. `Wakes so far: <n> (no cap).`, `Wakes so far: <n> of <N>.`, `Stopped: reached the wake cap (<N>).`
- `Reconnecting: listening resumes automatically.` means listening is recovering from a sleep or network gap. No action is needed.

**Rules**
- `turn_observed` counts handled wakes. It goes up by one when the turn after a dispatched wake ends.
- It can be early by one when the user's own turn ends between a dispatch and its wake turn. It is for diagnosis only and does not prove that the user saw the message.
- Call no tools.
