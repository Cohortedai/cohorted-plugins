# Cohorted spike plugin (round 2), throwaway

EXPERIMENTAL. For testers only. Not a finished plugin. See [../README.md](../README.md) and [../SPIKE-RESULTS.md](../SPIKE-RESULTS.md).

Plugin id `cohorted-spike-wake`, version 0.0.3. For the spike round of the Cohorted OpenClaw plugin plan (the plan is not published). Not for release. Dev site only.

Below, `<wake-r3 folder>` means the path of this folder on your machine.

## Before you start

You must uninstall the two old spike plugins first. They both declare the same `cohorted` MCP server, and the plugin id `cohorted-spike-wake` is also the id of the old wake spike.

## Steps, in order

Each step says what to type, what to paste back to the maintainers, and what a pass looks like. Paste back only the output you are asked for.

### Step 0: uninstall the old spike plugins

Type in a shell:

    openclaw plugins uninstall cohorted-spike-plain
    openclaw plugins uninstall cohorted-spike-wake

Paste back: the output of both commands.
Pass: both commands finish with no error.

### Step 1: install this plugin, and read its inspect output (S20a, S1b)

Type in a shell (no `--force`):

    openclaw plugins install <wake-r3 folder>

Approve the capability review when it shows. Then type:

    openclaw plugins inspect cohorted-spike-wake --runtime --json

Paste back: the capability review text, and from the inspect output the `status`, `diagnostics`, `commands`, `tools`, `services` and `mcpServers`.
Pass: the install works; `status` is `loaded`; `diagnostics` is empty; the review shows conversation read access and the two tools `lw_fetch_factory` and `lw_fetch_static`. If no review shows, paste back what the install printed.

### Step 2: restart the Gateway

Restart the OpenClaw Gateway with the restart command you normally use. (The plan names no command here.)

Paste back: "restarted" and any error.
Pass: the Gateway starts and the chat shows the `/lw-` commands.

### Step 3: state folder check (S12b)

In a shell, type:

    echo "$OPENCLAW_STATE_DIR"

If the output is empty, the variable is unset. In the chat, type this (no argument, so your state path is not kept in the chat history):

    /lw-s12b

Paste back: the reply line (`S12b gateway=... default=...`), and whether the shell value is unset or the default `~/.openclaw` folder (say yes or no; do not paste the path).
Pass: `default=yes` when the shell value is unset or is the default folder. If the reply says `default=no`, paste back that fact and the maintainers note it.

### Step 4: list the skill command names (S22c)

Type in a shell:

    openclaw gateway call commands.list --params '{"scope":"text","includeArgs":true}' --json

Paste back: the command names of the five spike skills (`cohorted`, `cohorted-read`, `listen`, `status`, `stop`).
Pass: all five names are listed.

### Step 5: read the Code Mode setting (S15, part 1)

Read the value of `tools.codeMode` in the OpenClaw config (in the Control UI or the config file). Change nothing.

Paste back: the value you read.

### Step 6: fetch tool, factory form (S15, parts 2 to 5)

In the chat, type:

    /lw-s15 factory

Wait for the reply. Then type:

    /lw-s15-report

In a normal chat message (not a command), type:

    Without calling any tool, say yes or no: is lw_fetch_factory in your tool list? Is lw_fetch_static?

Then type:

    /lw-s15 static

Then type:

    /lw-s15-report

Paste back: the two `/lw-s15` reply lines, both `/lw-s15-report` outputs, and the model's yes or no answer.
Pass (factory form): the reply shows `status=settled` and the value `CARD LW-OK factory calls=1`; the report shows 3 or 4 arguments, `arg0=string`, keys `tenant,reference`, `sourceMatch=true`, `owner=cohorted-spike-wake`; the model answers `no` for `lw_fetch_factory`.
If the factory form fails and you need the rest, paste back the lines; the maintainers decide the next step.

### Step 7: card notice and system event (S19)

In the chat, type:

    /lw-s19

Look at the chat. Then, in a normal chat message, type:

    Without calling any tool: which exchange ID did the last system event name? Quote the first line of the last card, if you can see it.

Paste back: the `/lw-s19` reply, what the card looked like (fence, quote lines, emoji shown or not), the model's answer.
Pass: the card shows with the fenced block, the two quote lines and the emoji; the model names `00000000-0000-4000-8000-000000000019`; the model cannot quote the card line.

### Step 8: timed calls from the background, four runs (S23)

Use this order: plain open, plain closed, bg open, bg closed. You may skip the two `bg` runs when both `plain` cases pass. Say so when you paste back.

Case "open" (dashboard tab stays open):

1. Type `/lw-s23 plain 5`. Keep the dashboard tab open.
2. Wait 60 seconds. Type `/lw-s23-report`.
3. If any line shows `pending`, wait 30 seconds and type `/lw-s23-report` again. Repeat every 30 seconds until no line shows `pending`, or until 155 seconds after the `armed` reply. Then stop.

Case "closed" (dashboard tab closed):

1. Type `/lw-s23 plain 30`.
2. Within 5 seconds of the `armed` reply, close the dashboard tab. If you cannot close it, reload it instead, and say which you did.
3. Wait 60 seconds with no dashboard open.
4. Open the dashboard and the same chat again. Check whether two `S23` notices are shown in the chat. Paste back what you see.
5. Type `/lw-s23-report`. If any line shows `pending`, wait 30 seconds and repeat the report, up to 180 seconds after the `armed` reply.

Repeat the two cases for `bg`: `/lw-s23 bg 5` (open) and `/lw-s23 bg 30` (closed). Skip these if both `plain` cases passed.

Keep no other OpenClaw client open on this chat during the runs.

Paste back, for each run: the `armed` reply, the last `/lw-s23-report` output (all lines), whether the two notices were shown in the closed case, and which of the two tab actions you did.
Pass for one form: both cases pass. A case passes when, for both arms, `gen` is `defined`, `fork` is `settled:S23-FORK-OK`, `post` is `posted`, both notices show in the chat (closed case: after you open the chat again), and `authority-expired=no` on every line. A line with `pending` at the last report, or any error, fails the case.

### Step 9: S21 (only if one S23 form passed both cases)

S21 uses the form of the most recent `/lw-s23` run. So run it right after the last run of the form that passed both cases. If `plain` passed both cases and you did not run `bg`, the latest run is `plain`, and that is right. If you ran `bg` after `plain`, the latest run is `bg`; run `/lw-s23 plain 5` again first, with the tab open, and wait for the report.

Type:

    /lw-s21

Right away, in a normal chat message, type:

    Count from 1 to 300, one number per line.

Wait for the long reply to finish, then wait for 20 seconds after the `/lw-s21` reply. Type:

    /lw-s21-report

Paste back: the `/lw-s21` reply, the `/lw-s21-report` output, and where the card showed in the chat (before, during or after the long reply).
Pass: any recorded outcome (`fork`, `seconds`, `post`).

### Step 10: tool names with Code Mode on, then off (S22a and S22b)

(a) With your current `tools.codeMode` setting, type in a normal chat message:

    List the exact names you would call for the Cohorted tools whoami, task_create, a2a_get, a2a_fetch_delivery and code_run. Then call only whoami.

Paste back: the names the model listed, and the name of the real `whoami` call (from the tool-call display).

(b) Set `tools.codeMode` off yourself. Repeat (a). Then restore the old value. Paste back the names listed and the real call name in this mode.

Pass: the names are recorded in both modes, and the five command names are recorded (step 4).

### Step 11: stop paths (S17)

(1) Type `/lw-s17`. Paste back the reply (the child pid).
Then type in a shell:

    openclaw plugins reload cohorted-spike-wake --wait

Then type `/lw-s17-report`. Paste back the report.

(2) Type `/lw-s17`. Restart the Gateway (step 2 command). Type `/lw-s17-report`. Paste back the report.

(3) Type `/lw-s17`. Stop the Gateway. In a shell, type `pgrep -f child.py` (read only; do not use `pkill`). Start the Gateway again. Type `/lw-s17-report`. Paste back the `pgrep` output and the report.

Pass: at reload, restart and stop, at least one stop path is logged (`stop by=...`, `onDispose`, `signal.abort`, `gateway_stop` or `service.stop`), the child is gone (`child-exit` logged and `alive: no`, and `pgrep` finds nothing).

### Step 12: second install (S20b)

Type in a shell (no `--force`):

    openclaw plugins install <wake-r3 folder>

Paste back: what the command printed (it refuses, updates in place, or asks again).
Pass: the result is recorded.

## What the commands print

- `/lw-s12b`, `/lw-s12b unset`, `/lw-s12b <value>`: one line. The argument form echoes no path.
- `/lw-s15 factory|static`, `/lw-s15-report`: the fork status and the fetch tool record.
- `/lw-s19`: the post result (`status=...`).
- `/lw-s21`, `/lw-s21-report`: the fork result, seconds, post result.
- `/lw-s23 <plain|bg> <5 to 120>`, `/lw-s23-report`: one line per arm (`a` and `b`), each with `gen`, `fork`, `post` and `authority-expired`.
- `/lw-s17`, `/lw-s17-report`: the child pid, then the last lines of the local log `s17-events.log` in this folder.

## Notes

- Each command replies once and never more than 1500 characters.
- The log files (`s17-events.log`) stay in this folder. They hold no message text, token, key or argument value.
- Do not run `pkill`. Use `pgrep` only to look.
