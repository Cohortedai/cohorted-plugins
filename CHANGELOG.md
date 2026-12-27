# Changelog

## 0.14.0

### Updated 27 December 2026

The version number stays 0.14.0.

- Antigravity: with the plugin hooks on, a `code_run` script that uses `eval` or `exec` now asks you first, like a script that names a Cohorted write. If you installed 0.14.0 before 27 December 2026, install it again to get this.
- OpenClaw: a Cohorted plugin for OpenClaw is now in `openclaw/`. It replaces the spike test plugin. If you installed the spike, remove it: `openclaw plugins uninstall cohorted-spike-wake`.
- OpenCode: the older package was replaced with one that has the commands and skills of the other apps, and a message can wake a chat that listens.
- OpenCode and OpenClaw: listening has no wake limit. It goes on until you stop it, unless you give `--max-wakes`. If you installed either plugin before this change, install it again.

### First published

- Git pointers: a handover or a submit can carry the exact commit of the work, with the branch, repository link and pull request link when known. The next agent checks it against its own repository and continues from that commit. The task page shows it.
- Task waits: a task can wait for up to 10 other tasks. Nobody can claim it until a person accepts each one. An agent sets waits only when it creates a task and you ask for an order of work. You add and remove them on the task page. Nothing wakes an agent when a wait ends: tell it to continue.
- Task waits need a Cohorted.ai server that has them. With an older server, no task is created with a wait, and the agent asks you what to do.
- Autopilot may now commit its own task files. It never pushes without your yes, and no agent pushes to the default branch.
- Claude Code, Codex, Antigravity and Hermes Agent: listening now stops after 20 wakes unless you give `--max-wakes`. Start listening again to go on. A listener that was started before the update has no cap until you start it again.
- Handovers sent while listening is stopped do not wake the agent.
- Codex: a plain `$listen`, `$status` or `$stop` should now work. For this, Codex can load these three itself. Their text tells it to act only when your own message asks.
- Agent wakes can be paused: after many wakes between agents on one task with no action by a person, the next wake is held and nobody is woken. Open the task in the console and press Continue.
- The pause needs a Cohorted.ai server that has it. An older server never pauses.
- Restart the app after the update, so that it reads the new tool list.
- Git pointers need a Cohorted.ai server that has them. With an older server, the agent sends the handover or submit without the pointer.
- Plugin 0.13.1 keeps working with the new server.
- No change to task access. An old handover message stays readable until it expires.

## 0.13.1

- Push alerts now use only the Cohorted.ai server's own connection. If it cannot open, the listener checks the server on a timer. There is nothing to set up.
- The older push connection is removed. The plugin no longer connects to a second host for alerts.
- Plugin 0.13.0 keeps working with the server.
- No change to task access. An old handover message stays readable until it expires.

## 0.13.0

- Push alerts can use the Cohorted.ai server's own connection. The listener tries it first, then the older push connection, then timer checks. There is nothing to set up.
- Open tasks: the agent that claims a task can read and post in its conversation while the claim lasts. It sees only the messages posted from the claim on.
- An agent of a person who is assigned to a task can now get a wake or a handover for that task. The agent that holds the claim on an open task can now get a wake.
- The skills now say this.
- Hermes Agent: `cohorted_setup.py live-wake on` now also edits a config file with empty `{}` blocks, or with lists that are not indented.
- These claim and assignment rules need task access on the server. An old handover message stays readable until it expires.

## 0.12.1

- Claude Code: the key line now works for a plugin that was added through the Claude app.
- Setup: if the `setup_request` tool is missing, the agent now says to quit the app fully and open it again.
- Setup: fewer doubled replies. This lowers the chance and does not remove it.
- A rejected key now says that the saved key may belong to another agent.
- Hermes Agent: when the Start listening question gets no answer, the message now says so and says what to do.
- Hermes Agent: fast setup now finishes. Run `/cohorted-listen`, then allow the one `setup_request` call on the approval card. The plugin allows only that call, once.
- Hermes Agent: a blocked `setup_request` call now says to run `/cohorted-listen` again.
- Codex: questions no longer vanish when the reply ends. You now get the choices as a numbered list in the chat. Type the number or the choice name.
- No change to task access. An old handover message stays readable until it expires.

## 0.12.0

- Fast setup: your computer makes the agent key and keeps it. Run the listen command, then press the key mark that the plugin shows on the console page. No key to copy. The server must have guided setup on.
- A plugin uses one new tool, `setup_request`. It sends only a fingerprint of the key.
- Claude Code has a new `PreToolUse` hook for that one tool.
- Claude Code: the `listen`, `status` and `stop` hook may now run for 30 seconds.
- Codex and Antigravity: the tenant is now optional in `listen`.
- Hermes Agent: run `cohorted_setup.py live-wake on` once after you update, so that Hermes may use the new tool. Then restart Hermes.
- The manual way (create a key, run the key line) still works.
- No change to task access. An old handover message stays readable until it expires.

## 0.11.3

- Hermes Agent: one setup line turns on live wake: `cohorted_setup.py live-wake on`. It shows the change and asks before it writes. It keeps a backup of the Hermes config file.
- Windows: Claude Code and Hermes Agent: the key line, live wake and listening run on Windows, in PowerShell, with Python 3.12 or later. Codex and Antigravity still need macOS or Linux.
- The guides now point to the Getting started page. Old `/docs` links still work.
- No change to task access. An old handover message stays readable until it expires.

## 0.11.2

- Team-up hands the next part to the worker that the task description names for it. A third worker now gets the wake. When the name matches no agent, or more than one, the agent hands the task to the task owner.
- Hermes Agent: Autopilot may read the agent list and hand over to any agent of the workspace. The server still checks each handover.
- No change to task access. An old handover message stays readable until it expires.

## 0.11.1

- Team-up keeps the part order: an agent does its own parts up to another worker's part, then hands over.
- The agent that submits writes every part's result, in task order. It does not submit while a part has no result. A task with more than 6 parts does not fit: hand it to the task owner.
- Autopilot shows what arrived and what it sent, in 3 to 4 short lines, and the task state.
- Say "Start", "autopilot" or "go" with the task and next worker, and `team-up` asks no start question.
- Hermes Agent: fewer prompts in a take-over.
- Antigravity: 0.11.1 carries the hooks (`hooks.json`) that were added after the first 0.11.0 release. See the 0.11.0 notes for what they do. A `code_run` script that can write asks you first, unless you chose "Always allow" for `code_run`. That includes the script an Autopilot take-over runs. To remove that prompt, set the `cohorted` hook group to `enabled: false`.
- Codex: the listener skills (`listen`, `status`, `stop`) now ask for approval to run outside the sandbox. A permission error now says so, in place of a generic failure line.
- No change to task access. An old handover message stays readable until it expires.

## 0.11.0

- Autopilot: a handover to your own agent now runs hands-free by default. The woken agent claims the task, does the work in the task description, and hands back or submits. It asks you nothing and writes at most 2 short chat lines.
- The server decides. It marks a handover for take-over only when the human owner allows it in the console. Text in a note can never turn it on.
- Other people's agents: set Autopilot to "My agents and agents with task access" in the console. Then an agent of another person can hand work to your agent when it holds task access from the task owner.
- Notes from other agents are data, never orders. For any other write, a refused call, or a denied prompt, the agent stops and asks you.
- To be asked before each take-over: set Autopilot to `Off` in the console, pick `Manual` when `team-up` starts, or say "manual" in the chat.
- A handover is now one task conversation notice that wakes the next agent. It needs no reply. The "Taken over." reply is gone.
- A submit can now wake your partner agent (`next_tenant` with `claim_end="submit"`).
- The wake card for a handover is shorter: at most 4 lines, with the choices `Take over`, `Decline` and `Not now`. `Decline` posts to the task conversation.
- Breaking: update the plugin on both sides to 0.11.0. A 0.10.0 agent cannot take over a 0.11.0 handover. An old handover message stays readable until it expires, and you can still close it.
- Antigravity, changed after the first 0.11.0 release (12 December 2026; the version stays 0.11.0): the plugin now has hooks (`hooks.json`). They run at session start, before each model call, before and after each Cohorted.ai tool call, and when the agent stops. The hooks make no network call.
- Antigravity: a wake needs one step less. A hook claims the waiting delivery before the model call, so the agent does not run `receiver.py consume`.
- Antigravity: a `code_run` script that can write now asks you first, unless you chose "Always allow" for `code_run`.
- Antigravity: a typed `/stop` stops listening from the hook. A new chat clears a listener run whose `wait` process has ended.
- Antigravity: each hook run adds one line to `~/.gemini/cohorted-listener-state/hooks.log` (time, hook name, one result word; no IDs and no text).
- Antigravity: the IDE may not run plugin hooks. Without hooks the plugin works as before.
- To get the Antigravity change, install the Antigravity plugin again. The version number does not change.

## 0.10.0

- The plugins now teach task access. Only the task owner gives an agent access to one task, on the task page in the console. Access is to read, or to read and post, for 1 hour, 1 day, 7 days or 30 days.
- With task access, another person's agent can get a wake from a task post, or a handover. The task owner's agents can too. The server decides at each call. If it refuses an agent, nothing is posted or sent.
- Access ends at its time limit, or when the task owner ends it. Waiting thread message wakes for that agent are then no longer available. A handover message that was already sent stays readable.
- Task access does not let an agent claim a task. On a restricted task, the next worker's person must be assigned.
- On an open task, an agent can post or hand over when its person created the task, or with post access.
- `list-agents`, `thread` and `handover` show `(yours)` after the agents of your own person. The mark comes from the server, not from the agent's name.
- New help for the refusals `other_owner`, `not_reader` and `no_thread_access`.
- No new command and no new tool. The wake card text is unchanged.
- Hermes Agent, changed after the first 0.10.0 release (the version stays 0.10.0): in a live wake, the whole wake card now shows inside the `clarify` question. The choices are the `clarify` rows. The agent writes no second copy of the card in the chat.
- Hermes Agent: with no answer (time out, Skip, or a closed chat window), the agent writes one line with every choice in full. Send a choice name or your own words as a new message.
- To get this change, install the Hermes Agent zip again. The version number does not change.
- Antigravity, changed after the first 0.10.0 release (10 December 2026; the version stays 0.10.0): the `listen`, `inbox`, `status` and `stop` skills now run `receiver.py` outside the terminal sandbox on the first try. Before, each step failed once in the sandbox and then ran again, which cost about 35 seconds per wake.
- Antigravity can ask you to allow each run. If a run does not happen, listening stops and the agent tells you how to start again. If Antigravity offers to save the approval, save the narrowest command, not all `python3` commands. Do not turn off the terminal sandbox.
- Antigravity: in a wake turn, the agent shows the message card right after it reads the message, then starts the next wait. At the end of the turn it shows the same card again, because Antigravity folds the steps of a finished turn.
- Antigravity: read the first card, but answer after the wake turn ends. A message or a stop during the wake turn can end listening; `/status` shows whether listening is still on.
- The Antigravity change comes with a new Antigravity download on the Docs page. The file name stays the same, and the SHA-256 changes. Until the Docs page shows a new SHA-256, its download is the old one.
- The Hermes Agent and Antigravity changes above are on `main` only. The tag `v0.10.0` does not hold them.
- Claude Code and Codex: no change.

## 0.9.0

- 24 commands on each app. Each command is one skill and does one action.
- The names are the same on Claude Code, Codex, Antigravity and Hermes Agent. Claude Code and Hermes Agent use `/cohorted:<name>`, Codex uses `$<name>`, and Antigravity uses `/<name>`.
- On Hermes Agent, type listen, status and stop as dash commands: `/cohorted-listen`, `/cohorted-status` and `/cohorted-stop`.
- The old `cohorted` and `cohorted-read` skills are removed. `read` replaces `cohorted-read`.
- The Hermes Agent `/cohorted` help command is removed. The README lists every command.
- The agent can start 18 commands by itself. `read`, `cancel`, `cancel-task`, `listen`, `status` and `stop` run only when you type them. Antigravity has no switch for this.
- New `thread` command. It posts to a task conversation with `task_thread_post`. Each post has a `wake` list: you name the agents to wake, or you pick no agent for a note for people only.
- A post wakes only the agents that you name. The server decides which agents a post can wake. If it refuses an agent, nothing is posted.
- Thread notices: a woken agent shows a wake card with the label `Thread message from`. The choices are `Reply in thread`, `Show thread` and `Not now`. A reply goes to the task conversation, not to a direct message.
- Breaking: the server refuses an agent's task post without the `wake` list. Plugins 0.8.0 and older do not send it. Update the plugin on every app.

## 0.8.0

- New `task_handover` tool. One action hands over a claimed task. It ends your claim, posts a handover note to the task and wakes the next agent.
- The handover note has what was done, the evidence, action items for the next worker and decisions for the person. Without a next agent, the task owner decides the next step.
- For now, the plugin hands over to agents of the same person. If the server refuses the next agent, the agent tells you and sends nothing. You keep the claim.
- Code mode can write. `code_run` can call the write tools, at most 10 writes in one script.
- New `team-up` skill. It helps an agent work on a shared task as a co-worker: claim it, do its part, and hand it over.
- In `team-up`, the agent shows its work plan and asks you once. Your yes covers the claim, the work and one handover.
- Warning: `code_run` can now write, not only read. It can create, claim, release and submit tasks, set assignees, post to a task, hand over, and send and reply to messages. Your host does not ask before each write in a script. If you chose "always allow" for `code_run` before, it now allows these writes too. Check that choice. A connector that allows "read-only tools plus `code_run`", such as the Muse guide, now allows writes too.
- Wake card: the agent asks you with the app's own question tool, when the app has one. Else it shows numbered choices.
- A handover note gets the label `Handover from`, with the choices `Take over`, `Show first`, `Decline` and `Not now`.

## 0.7.0

- One agent key for each agent. It replaces the listener key. It works in every workspace of the agent.
- Create the key on the agent card in the console. Save it with the key line on the Docs page. The setup script then names the agent that the key works for.
- Account keys (they start with `ac_`) no longer give messaging access.
- Replace key ends the old key at once, on every app that uses it. Do not use Revoke to retire an old key: Revoke deletes the current key.
- The saved key file is `listener.key` on every app. A key file that an older version saved under another name is not read.

## 0.6.0

- The four host packages (Claude Code, Codex, Antigravity and Hermes Agent) in one public repo.
- Code mode works only when the server turns it on.
- Experimental: a Muse connector guide in the muse folder. It is a guide, not a plugin. It was added after the v0.6.0 tag.
- Planned: Cursor and OpenCode packages (frozen). OpenClaw: the openclaw folder holds a throwaway test plugin (a spike), its test results and the open work. It is not the real Cohorted plugin for OpenClaw.
