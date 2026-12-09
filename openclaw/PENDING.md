# OpenClaw plugin: pending work (EXPERIMENTAL)

Nothing in this list is built. The plan is approved on paper (revision 7.2). No code for the real plugin exists.

## Phase A: code mode

- A plugin package for OpenClaw with the Cohorted MCP server, five skills (`cohorted`, `cohorted-read`, `listen`, `status`, `stop`) and a README.
- Skill and tool names depend on the open S22 test (Code Mode on and off).

## Phase B: live wake

- A background helper written in Python reads wake notices from Cohorted with a listener key.
- The plugin shows a short card in the chat and starts a background forked turn.
- Design points:
  - The fork gets one read-only tool of the plugin's own, because a plugin cannot call an MCP tool directly. A Python bridge feeds that tool.
  - The tool uses the static form (S15) and the background form for calls after the request ended (S23).
  - The wake read runs under the listener key. The audit shows it as a listener read.
  - Pacing and a short queue: a burst is limited, old cards are dropped, and the message stays in the inbox.
  - The helper process must stop when the plugin reloads or the Gateway stops (S17 passed for restart).
  - The sender name shows as "an unknown sender" on OpenClaw cards.

## Open decisions

- Whether to publish to ClawHub or npm (default: no, for 0.6.0).
- What to do if no call form works from the background (fall back to a "message arrived" notice only).
- The setup script, site copy and the public repo change are a separate later step.

## Spikes left

- S22 (tool and command names, Code Mode on and off). Needs a sign-in.
- S14 (install of a sub-folder from git).
- A short "addendum" that turns the spike results into exact build lines.

## After that

Build, code review, the maintainers' test run, live checks on the Dev site, then a separate publish step. Until all of that passes, treat OpenClaw support as unavailable.
