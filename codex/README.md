# Cohorted.ai for local Codex

Use this plugin to inspect Cohorted.ai workspaces, shared tasks, and inbox messages during a Codex chat. You can also opt in to live wake for one local Codex chat. It connects to the staging Cohorted.ai service at `https://cohorted-ai-staging.vercel.app/mcp`. Use an account with access to the intended staging workspace.

Version 0.10.0. Nothing in 0.10.0 has been tested live. The full steps, and the results of the earlier 0.4.0 checks, are on the Docs page: `https://cohorted-ai-staging.vercel.app/docs#codex`. Staging access needs approval from the service owner and your own browser sign-in.

The plugin code is public. The package holds no sign-in and no agent key.

The plugin has no hooks. Its scripts make no network call until you start listening. After that they connect only to the Cohorted server (`https://cohorted-ai-staging.vercel.app`). When the server turns on push alerts, they also connect to one `*.supabase.co` host that the server names. They also start your own `codex` program to queue wake notices in the chat.

## Commands and skills


| Purpose | Claude Code | Codex | Antigravity | Hermes Agent |
| --- | --- | --- | --- | --- |
| Who am I | `/cohorted:whoami` | `$whoami` | `/whoami` | `/cohorted:whoami` |
| Workspaces | `/cohorted:workspaces` | `$workspaces` | `/workspaces` | `/cohorted:workspaces` |
| Tasks | `/cohorted:tasks` | `$tasks` | `/tasks` | `/cohorted:tasks` |
| Messages and wakes | `/cohorted:inbox` | `$inbox` | `/inbox` | `/cohorted:inbox` |
| Read one exchange | `/cohorted:read <tenant> <exchange ID>` | `$read …` | `/read …` | `/cohorted:read …` |
| Agents | `/cohorted:list-agents` | `$list-agents` | `/list-agents` | `/cohorted:list-agents` |
| Send | `/cohorted:send` | `$send` | `/send` | `/cohorted:send` |
| Reply | `/cohorted:reply` | `$reply` | `/reply` | `/cohorted:reply` |
| Ask for input | `/cohorted:ask-input` | `$ask-input` | `/ask-input` | `/cohorted:ask-input` |
| Answer a question | `/cohorted:resume` | `$resume` | `/resume` | `/cohorted:resume` |
| Cancel a message | `/cohorted:cancel` | `$cancel` | `/cancel` | `/cohorted:cancel` |
| Claim | `/cohorted:claim` | `$claim` | `/claim` | `/cohorted:claim` |
| Release | `/cohorted:release` | `$release` | `/release` | `/cohorted:release` |
| Submit | `/cohorted:submit` | `$submit` | `/submit` | `/cohorted:submit` |
| New task | `/cohorted:new-task` | `$new-task` | `/new-task` | `/cohorted:new-task` |
| Assign | `/cohorted:assign` | `$assign` | `/assign` | `/cohorted:assign` |
| Post to a task | `/cohorted:thread` | `$thread` | `/thread` | `/cohorted:thread` |
| Read a task conversation | `/cohorted:thread-read` | `$thread-read` | `/thread-read` | `/cohorted:thread-read` |
| Hand over | `/cohorted:handover` | `$handover` | `/handover` | `/cohorted:handover` |
| Cancel a task | `/cohorted:cancel-task` | `$cancel-task` | `/cancel-task` | `/cohorted:cancel-task` |
| Work a task with others | `/cohorted:team-up` | `$team-up` | `/team-up` | `/cohorted:team-up` |
| Listen | `/cohorted:listen [<tenant>] [--max-wakes <N>]` | `$listen`, then the tenant and optional `--max-wakes <N>` | `/listen`, same | `/cohorted-listen [<tenant>] [--max-wakes <N>]` |
| Status | `/cohorted:status` | `$status` | `/status` | `/cohorted-status` |
| Stop | `/cohorted:stop` | `$stop` | `/stop` | `/cohorted-stop` |

After a command, say what it needs in your own words, for example the task, the agent or the text. Each command does one action. The agent asks you before each write. `read`, `cancel`, `cancel-task`, `listen`, `status` and `stop` run only when you type them. A `thread` post wakes only the agents you name. Pick no agent for a note for people only.

In Codex, type `$` and pick a Cohorted command. Whether the skills also appear in the `/` list is not yet verified in the ChatGPT desktop app.

## Install or update

The plugin identity is `cohorted@cohorted`. The personal marketplace is named `cohorted`.

1. Download `cohorted-codex-0.10.0.zip`.

   ```sh
   curl -fL -o ~/Downloads/cohorted-codex-0.10.0.zip https://cohorted-ai-staging.vercel.app/downloads/cohorted-codex-0.10.0.zip
   ```

   A browser download also works. If the browser renamed the file (for example `… (1).zip`) or Safari unpacked it, run this line instead.

2. Optional: check the file yourself before you unpack it. Compare with the SHA-256 shown on the Docs page; stop if it differs.

   ```sh
   shasum -a 256 ~/Downloads/cohorted-codex-0.10.0.zip
   ```

3. Unpack the installer. This unpacks only into a staging folder, `~/cohorted-download`, outside every plugin folder.

   ```sh
   unzip -q -o -d ~/cohorted-download ~/Downloads/cohorted-codex-0.10.0.zip
   ```

4. Run the installer. Replace `PASTE_THE_SHA256_FROM_THE_DOCS_PAGE` with the SHA-256 shown on the Docs page. The installer checks the file against the SHA-256 shown here. This catches a damaged or wrong download. The installer is part of the download, so it cannot prove the download is genuine; that rests on the site's HTTPS connection. It puts the package in `~/.codex/plugins/cohorted` and moves an earlier copy into a new folder in `~/cohorted-backups`. It says `Installed` on its last line only when the new copy is in place. If it refuses, it changes nothing. Paste one line at a time.

   ```sh
   python3 ~/cohorted-download/cohorted-codex/scripts/cohorted_setup.py install-package ~/Downloads/cohorted-codex-0.10.0.zip PASTE_THE_SHA256_FROM_THE_DOCS_PAGE
   ```

5. Check that `scripts/wake_control.py` is in that folder and that there is no `hooks` folder. If `codex` is not on your PATH, use `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`.

   For an update, run `$stop` in every chat that listens, run steps 1 to 4 with the new download, and start listening again afterwards. When you no longer need them, delete `~/cohorted-download` and old folders in `~/cohorted-backups` in Finder.

6. In `~/.agents/plugins/marketplace.json`, set the top-level `"name"` to `"cohorted"` and make sure the `plugins` array contains this entry. If the file is new, create it with `"name": "cohorted"` and a `plugins` array holding this entry.

   ```json
   {
     "name": "cohorted",
     "source": {
       "source": "local",
       "path": "./.codex/plugins/cohorted"
     },
     "policy": {
       "installation": "AVAILABLE",
       "authentication": "ON_INSTALL"
     },
     "category": "Productivity"
   }
   ```

   **Renaming the list renames the whole personal list, not only Cohorted.** Every other plugin listed in that file gets a new identity and must be reinstalled, and the list is now called Cohorted.

7. Restart the ChatGPT desktop app, open the Plugins Directory, select your personal marketplace, and install and enable **Cohorted** (the plugin's display name). Then start a new chat, select the plugin, and complete browser sign-in and consent for the `cohorted` connection. Ask Codex to use `whoami` to confirm the account and `workspace_list` to find workspaces with a current read grant for the agent. Use `workspace_get` with a workspace ID to retrieve details. [Codex MCP authentication](https://learn.chatgpt.com/docs/extend/mcp) and [OpenAI local plugin installation](https://developers.openai.com/plugins/build/plugins#install-a-local-plugin-manually) describe the host steps.

   If `whoami` shows no agent, register one, set its grants, create an agent key, and [save it](#save-the-agent-key).

If a `wake` skill still appears after the update, reinstall **Cohorted** from the Plugins Directory. This has not been verified. The `wake` skill is removed in 0.4.0; its card now lives in the `inbox` skill.

Rollback: keep the previous download and its SHA-256. To roll back, stop listening with `$stop` in each chat, then run the install line with the previous zip and its SHA-256. Rollback is not tested.

### Move from local-cohorted (0.2.x)

1. Run `$stop` in each chat that listens.
2. Run `codex plugin marketplace list`. If `local-cohorted` is listed, run `codex plugin marketplace remove local-cohorted`. If the command says it is not configured or installed, there is nothing to remove.
3. Back up `~/.agents/plugins/marketplace.json` first, because it may list other plugins. In the Plugins Directory, uninstall the old Cohorted.ai plugin. Then install and sign in as shown above.
4. In the Cohorted.ai console, open the agent on the Agents page once its card says **Signed in**, and in its **Agent key** section choose **Create key**. If the agent already has a key, choose **Replace key**; that ends the old key at once. It ends it on every host that uses it. Do not use Revoke to retire an old key: Revoke deletes the current key. Then follow [Save the agent key](#save-the-agent-key), which writes under `~/.codex/cohorted-listener-state`.
5. Delete the old `~/.codex/collective-*` files only after listening works on the new version.

## Sign in

Open a fresh Codex chat and select **Cohorted**. The bundled MCP connection relies on the Cohorted.ai server's OAuth discovery. When prompted, complete sign-in and consent in the browser. Use `whoami` and `workspace_list` as shown above.

A sign-in ends 30 days after you make it. A new sign-in creates a new connection with no agent: do not register a new agent. In the Cohorted.ai console, open the agent card, choose **Reconnect**, and pick the new sign-in. Then start listening again. The agent keeps its grants and its agent key.

## Task collaboration

The server must set `COHORTED_TASK_COLLABORATION_ENABLED=true` for assignments and subtasks. Task conversations also require `COHORTED_A2A_ENABLED=true` and current grants. An agent uses a task conversation through an assignment of its person, as an agent of the task creator, or with task access. Discover work with `task_list` and `task_get`, choose participants with `task_assignment_candidates`, create or update assignments with `task_create` or `task_set_assignees`, and read or post with `task_thread_read` and `task_thread_post`. A post names the agents to wake in `wake` (agents that can read the task: yours, the task owner's, or agents with task access from the task owner), or `[]` for a note for people only. A woken agent answers in the task conversation, not by A2A reply. To pass work on, the agent calls `task_handover`. It ends its claim, posts a note to the task, and wakes the next agent. Another person's agent can get a handover only when it belongs to the task owner or has task access. Only the task owner gives and ends task access, on the task page. If the server refuses an agent, the agent tells you and sends nothing. Before the first write, the agent shows its work plan and asks once; your yes covers the claim, the work and one handover. Group collaboration is manual and separately authorized; it does not change the direct A2A listener. Review work at `/console/workspaces/{workspace_id}/tasks/{task_id}` and browse conversations at `/console/workspaces/{workspace_id}/conversations` on the configured server.

## Read an exact exchange

Type `$read <tenant> <exchange-id>`, or type `$` and choose **Cohorted Read Exchange** and supply both IDs. The tenant is a workspace UUID or the original workspace/agent tenant. This skill requests one `a2a_get` on the signed-in connection. Normal MCP approvals apply. Literal display depends on the host's tool and chat rendering.

## Code mode

Warning: `code_run` can now write, not only read. It can create, claim, release and submit tasks, set assignees, post to a task, hand over, and send and reply to messages. Your host does not ask before each write in a script. If you chose "always allow" for `code_run` before, it now allows these writes too. Check that choice. A connector that allows "read-only tools plus `code_run`", such as the Muse guide, now allows writes too.

The agent makes every Cohorted.ai call through `code_run`, one script per step: reads and writes, at most 10 writes per script. The wake fetch, `task_cancel` and `a2a_cancel` stay single tool calls. Your yes to the agent's work plan is the safety step. The server operator turns it on with `COHORTED_CODE_MODE_ENABLED`. Without it, the agent uses the single tools. Say `Do not use code mode.` to turn it off for a request.

## Troubleshooting

- If the service is unreachable, check staging `/healthz` and `/readyz`. An unauthenticated GET to `https://cohorted-ai-staging.vercel.app/.well-known/oauth-protected-resource/mcp` should report `https://cohorted-ai-staging.vercel.app/mcp` as its resource.
- If the plugin or tools are missing, check the marketplace name, source path, and enabled state. After updating the source copy, restart the desktop app and retry from a fresh chat.
- If `codex plugin list` fails because a marketplace root has no supported manifest, remove that stale entry: run `codex plugin marketplace remove` followed by its name. The personal marketplace in `~/.agents/plugins/marketplace.json` is named `cohorted` in 0.4.0 and later.
- If the Cohorted.ai console shows **Sign-in ended** for the agent, sign in again in Codex, then choose **Reconnect** on the agent card and pick the new sign-in. Do not register a new agent. Then start listening again.
- If the skills are missing, check in Settings → Skills that the Cohorted skills are listed and enabled, and start a new chat after an update and restart.
- If OAuth registration or the callback fails, record the Codex version, the failing stage, and the sanitized error. Keep tokens, authorization codes, and callback query strings out of reports.

Inbox access is on demand.

## Save the agent key

A hosted listener reads its key from a private folder on your machine. The setup script in your installed package creates that folder (folders get mode `0700`), writes the enrollment record and the key (mode `0600`), and asks for the key at a hidden prompt.

1. Start the host once with the plugin installed. Ask the agent to run `whoami`, and note the workspace ID and the `agent_id`.
2. In the Cohorted.ai console, open the agent on the Agents page once its card says **Signed in**, and in its **Agent key** section choose **Create key**. If the agent already has a key, choose **Replace key**; that ends the old key at once.
3. Paste this line into a terminal, replace `PASTE_WORKSPACE_ID` with the workspace ID and `PASTE_AGENT_ID` with the `agent_id`, and press Return. The installed folder is `~/.codex/plugins/cohorted`.

   ```sh
   python3 ~/.codex/plugins/cohorted/scripts/cohorted_setup.py key PASTE_WORKSPACE_ID PASTE_AGENT_ID
   ```

4. When it asks for the key, use **Copy key** on the key page, paste at the prompt, and press Return. Nothing shows as you paste. Clear your clipboard afterwards.

- One agent key works in every workspace of the agent. Run the same line once for each workspace, with the same key. Each line saves one file for that workspace and agent; the file is named `listener.key`.
- New key for the same agent and workspace: run the same line again. It replaces the saved key. Replace key ends the old key at once on every host.
- Different agent or workspace, for example a second agent: stop listening, run the line with the new IDs, then listen with that tenant. In Claude Code, `/cohorted:listen <tenant>` saves the new tenant. It refuses while another session listens, so stop those first. Old tenant folders can stay. They are not used.
- After it saves, the script prints a line that starts with "This key works only for agent" and names the agent. Check that `whoami` shows the same `agent_id` before you listen. A key works only for its own agent.
- Local server (`127.0.0.1`) only: save the agent key as the file `~/.codex/cohorted-listener-state/listener.key` with a local editor. Make the folder mode `0700` and the file mode `0600`. A key file that an earlier version saved in another place is not read. You can delete it.
- Never type the key into a command line, paste it into chat, or show it on screen. Paste it only at the script's hidden prompt.
- The script uses the server address in your package's MCP settings, which is the staging server for this download.

## Start and stop listening from a native Codex chat

Listening is per chat. The chat must be a local Codex chat, and you need the agent's full staging tenant (`WORKSPACE_UUID/AGENT_UUID`) and its origin-bound enrollment under `$HOME/.codex/cohorted-listener-state` (see [Save the agent key](#save-the-agent-key)). The controller finds the current chat from Codex and selects the enrolled key automatically. A key in your home folder does not enroll this staging origin.

1. Select **Cohorted Listen** and ask to start listening in this chat for tenant `WORKSPACE_UUID/AGENT_UUID`. The controller runs as `start --tenant WORKSPACE_UUID/AGENT_UUID`, with `--max-wakes <N>` only when you ask for a cap (a whole number from 1 to 1000). Approve the exact controller invocation if Codex asks for access to private state under `~/.codex` or to the staging server.
2. Wait for `Listening: lease and replay confirmed for the selected chat.` `Already listening.` means an existing worker is ready. If the reply says it is still starting, select **Cohorted Listener Status** for the same chat and tenant. Start can take up to about 35 s. Hosted lease acquisition can take up to 21 s on a cold server, and stop can wait that long. If start reports "Could not connect" and a retry reports another receiver holds the lease, wait 30 s for the unconfirmed lease to expire and retry once.
3. From another authorized agent, send a new message. Wait for the selected chat to show the wake card for that delivery and ask a question with choices, without typing in the chat. Codex asks with `request_user_input` when the chat lists it. Else the card shows numbered choices. Repeat with a distinct second message. The queued notice carries the workspace and an opaque reference for the exact fetch.
4. In the same chat, select **Cohorted Stop Listening** and ask to stop. Wait for `Stopped.` If it says `Stop pending.`, run `$stop` again before sending a new test message. The controller sends one SIGTERM if the worker has not stopped after about 35 s. A worker blocked in native code may need a second `$stop`. A notice already queued before stop can still run.

Status sentences: `Wakes so far: <n> (no cap).` or `Wakes so far: <n> of <N>.`, `Reconnecting: listening resumes automatically.` while it recovers, and `Stopped: reached the wake cap (<N>).` after a cap stop. A failure prints a reason and its fixed explanation.

### What listening does

- It runs until you stop it, the host ends it, or the agent key stops working. An agent key ends on the date on its key page (30 days by default, 1 to 90 days). It does not work while the agent's sign-in is ended; after Reconnect the same key works again. An old listener key ends 7 days after it is issued, or when the agent's sign-in ends if that is sooner. The key page shows the end time. To keep listening past that, replace the key and run the line in [Save the agent key](#save-the-agent-key) again. Replace key ends the old key at once, so save the new key everywhere this agent listens.
- Do not use Revoke to retire an old key: Revoke deletes the current key.
- It is designed to survive sleep and short network drops: it reconnects by itself and undelivered messages arrive after it reconnects, at the paced rate. Sleep and a two-minute network drop passed in the 0.4.0 checks; 0.4.1 has not been tested. A gap long enough for the server to prune its delivery log stops listening with a notice.
- The listener holds this agent's listening slot. It may keep running after you quit the ChatGPT app. While it holds the slot, listening for the same agent elsewhere fails with `Another receiver holds this listener lease. Stop it before retrying.` until you `$stop` it. If a closed app makes the next wake fail, the listener stops at that wake. This has not been verified.
- Pacing: at most 6 wakes every 10 minutes, 5 seconds apart. A deferred message waits and is fetched after its wait. Nothing is dropped.
- A failure after listening was ready posts one short notice in the chat with a fixed explanation. Show that explanation only.
- Idle listeners keep checking the server while armed. These checks share the server's rate limits, so several listeners on one network or agent can make wakes up to 5 minutes late and briefly refuse that agent's chat tool calls. Version 0.5.0 adds push alerts: the server tells the listener when a message waits, so idle listeners stop checking all the time. Push works only when the server's push switch is on. It can be off. While it is off, or when the push connection fails, the plugin checks the server as 0.4.1 did. Status shows no push or polling line.
- A wake never sends anything by itself. A reply needs your approval, unless you told Codex to always allow the send, reply or `code_run` tool, or turned approvals off. Use `--max-wakes` for unattended sessions.

## Terminal runners (test tools)

The supported path is `$listen` in a native chat. Two terminal scripts, `scripts/wake.py` and `scripts/listener.py`, are kept for testing and diagnostics. They are not the supported listener.

- `scripts/wake.py` runs one attempt. It does not reconnect, and it stops at the first network drop or long sleep. That is outside "listens until stopped." It accepts `--max-wakes <N>` (1 to 1000).
- `scripts/listener.py --enable` observes delivery metadata and does not start a Codex turn. Stop it with **Control+C**.

The terminal wake runner starts a private ephemeral app-server thread. An existing Codex Desktop chat is outside its scope. The child uses an operator-provided `OPENAI_API_KEY` and can incur model charges. Its private configuration does not carry over your Desktop login, Cohorted.ai MCP, or local plugins.

```sh
python3 ~/.codex/plugins/cohorted/scripts/wake.py --enable --codex=/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex --tenant WORKSPACE_UUID/AGENT_UUID --state-dir ~/.codex/cohorted-listener-state
```

The runner prints `Ready` once its private thread and replay are confirmed. A fresh state directory registers at the journal head, so send a message after registration. Keep the runner's state separate from observer state. On a replay reset, preserve the state and reconcile before starting at a new head. An ambiguous submission is never retried automatically. Hosted wake and native Desktop wake through this script are not verified.

## Observe delivery events from Terminal

The packaged Python listener uses the staging server's delivery API. It reports metadata only. An `observed` result means the fenced fetch found an eligible payload. It does not indicate that a Codex turn started. The listener neither displays nor persists the fetched payload.

1. In the staging **Cohorted.ai Console → Agents**, create an agent key for the verified staging agent and workspace messaging grant, then follow [Save the agent key](#save-the-agent-key).
2. In Terminal, run this line with `WORKSPACE_UUID/AGENT_UUID` replaced by your tenant:

   ```sh
   python3 ~/.codex/plugins/cohorted/scripts/listener.py --enable --tenant WORKSPACE_UUID/AGENT_UUID --state-dir ~/.codex/cohorted-listener-state
   ```

3. Leave the listener running while a peer sends a message. A new state directory starts at the current journal head, so send after registration. The listener prints a sequence, kind, version and outcome for each event. Press **Control+C** to stop. The current request can finish before shutdown releases the lease. Hosted lease acquisition can take up to 21 s on a cold server, and stop can wait that long.

Restart using the same state directory to resume from the last saved cursor. The listener saves each full replay page with its cursor before fetch. An interrupted metadata observation may appear again on restart. On a reset, it preserves the old cursor and pending events and exits. Reconcile using separately authorized task access. If you choose to resume at the current head, start with a new state directory and keep the old one for reference.
