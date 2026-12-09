# OpenClaw spike results: EXPERIMENTAL

These are results of throwaway test cases for the Cohorted OpenClaw plugin. They show what OpenClaw 2026.12.x did on one test machine. They do not show that a plugin works.

Source labels: "user test run, 2026-12" means a person ran the steps in OpenClaw and reported the result. "log" means a maintainer test log from 2026-12-05 to 2026-12-07 (checked from the machine, not from a chat). "docs research" means a read of the OpenClaw docs and installed files, with no live run.

Result key: pass, fail, not run (blocked or not finished).

## Test cases

| Case | What it asked | Result | Meaning | Source |
| --- | --- | --- | --- | --- |
| S1 | Install the spike and read the version | pass | Install works. Version seen: 2026.12.2. | log |
| S1b | Does install save what the plugin declares (capabilities)? | pass | Install saves the accepted surface. The `gateway_stop` hook and the service were registered. | user test run, 2026-12 |
| S2 | Plugin-declared MCP server with OAuth sign-in | not run | The sign-in was not confirmed. The probe tool does not see plugin-declared servers. | log |
| S3 | Tool names the agent sees | not run | Depends on S2. | log |
| S4 | Skills listed in the manifest | pass | Skills load and show as commands. Invoking one in chat was not run in that pass. | log |
| S5 | Plugin command names and reply | pass (names) | Names are accepted. Commands appear in the chat only after `activation.onStartup: true` is set. A skill with the same name shadows a command. | log, docs research |
| S6 | Plain `index.js`, no build step | pass | A plain JavaScript file loads. No node_modules needed. | log |
| S7 | Host approval before write tools | pass (finding) | OpenClaw shows no host approval prompt for write tools. The skill rules must carry the approval rule. | user test run, 2026-12 |
| S8 | A forked turn that calls the plugin's own tool | pass | Works. Needs `contracts.conversationAccess`, `contracts.tools` and an `onSettled` function. | user test run, 2026-12 |
| S9 | Post a notice card into the chat | pass | The notice must be an object (not a string). | user test run, 2026-12 |
| S10 | Read session data inside a command | pass | Recorded as a pass. | user test run, 2026-12 |
| S11 | Plugin service that runs a Python child | pass | Recorded as a pass. | user test run, 2026-12 |
| S12 | Find the state folder | pass | Recorded as a pass. | user test run, 2026-12 |
| S12b | Is the Gateway's state folder variable set? | pass | The Gateway environment value was set. | user test run, 2026-12 |
| S15 | Plugin tool form seen by the model | pass | The static tool form works. The factory form is hidden from the model. | user test run, 2026-12 |
| S17 | Does the child process stop when the Gateway restarts? | pass | The child process stopped at Gateway restart. | user test run, 2026-12 |
| S19 | Notice plus system event | pass (with limit) | The notice posts. The card text is not visible to the model. | user test run, 2026-12 |
| S20 | Does a normal install show a capability review? | pass (finding) | A normal install shows only a trust prompt, not a capability review. | user test run, 2026-12 |
| S21 | Timing of a fork during a busy chat | pass | A fork settles in about 5.5 s. The post failed once, then posted. | user test run, 2026-12 |
| S22 | Tool and command names with Code Mode on and off | not run | Not finished. It needs a sign-in. | user test run, 2026-12 |
| S23 | Calls from the background after the request ended | pass for background form, fail for plain form | The plain form fails after 30 s (the caller authority expired). The background form works. | user test run, 2026-12 |

## Other findings (docs research, no live run)

- A plugin cannot call an MCP tool directly. The forked turn may use only tools the plugin registers itself.
- Gateway web hooks are off by default. Turning them on loosens a Gateway setting, so the plan avoids them.
- Services, timers and notices exist as APIs. Their live behaviour is what the cases above test.

## Not covered

S13, S14, S16 and S18 are not in this table. Nothing is claimed about them.
