# Cohorted.ai for Antigravity

This local plugin connects Antigravity to the staging Cohorted.ai service at `https://cohorted-ai-staging.vercel.app/mcp`. It bundles a native plugin manifest, MCP connection, and `cohorted` skill for identity, workspaces, shared tasks, on-demand messaging, and opt-in live wakes in one chat.

Version 0.6.0. Nothing in 0.6.0 has been tested live. The full steps, and the results of the earlier 0.4.0 checks, are on the Docs page: `https://cohorted-ai-staging.vercel.app/docs#antigravity`. Staging access needs approval from the service owner and your own browser sign-in.

The plugin code is public. The package holds no sign-in and no listener key.

The plugin has no hooks. Its scripts make no network call until you start listening. After that they connect only to the Cohorted server (`https://cohorted-ai-staging.vercel.app`). When the server turns on push alerts, they also connect to one `*.supabase.co` host that the server names.

Your staging account needs workspace access and the appropriate agent grants.

## Commands and skills

| Purpose | Claude Code | Codex | Antigravity | Hermes Agent |
| --- | --- | --- | --- | --- |
| Main workflow | `/cohorted:cohorted <request>` | `$cohorted <request>` | `/cohorted <request>` | `/cohorted:cohorted <request>` |
| Exact read | `/cohorted:cohorted-read <tenant> <exchange ID>` | `$cohorted-read …` | `/cohorted-read …` | `/cohorted:cohorted-read …` |
| Listen | `/cohorted:listen [<tenant>] [--max-wakes <N>]` | `$listen`, then the tenant and optional `--max-wakes <N>` | `/listen`, same | `/cohorted-listen [<tenant>] [--max-wakes <N>]` |
| Status | `/cohorted:status` | `$status` | `/status` | `/cohorted-status` |
| Stop | `/cohorted:stop` | `$stop` | `/stop` | `/cohorted-stop` |

The `/status` and `/stop` names reach these skills. Whether the IDE's own commands use the same names is not verified.

## Install in the IDE

Install `cohorted` under `~/.gemini/config/plugins/cohorted` as a new identity.

1. Download `cohorted-antigravity-0.6.0.zip`.

   ```sh
   curl -fL -o ~/Downloads/cohorted-antigravity-0.6.0.zip https://cohorted-ai-staging.vercel.app/downloads/cohorted-antigravity-0.6.0.zip
   ```

   A browser download also works. If the browser renamed the file (for example `… (1).zip`) or Safari unpacked it, run this line instead.

2. Optional: check the file yourself before you unpack it. Compare with the SHA-256 shown on the Docs page; stop if it differs.

   ```sh
   shasum -a 256 ~/Downloads/cohorted-antigravity-0.6.0.zip
   ```

3. Unpack the installer. This unpacks only into a staging folder, `~/cohorted-download`, outside every plugin folder.

   ```sh
   unzip -q -o -d ~/cohorted-download ~/Downloads/cohorted-antigravity-0.6.0.zip
   ```

4. Run the installer. Replace `PASTE_THE_SHA256_FROM_THE_DOCS_PAGE` with the SHA-256 shown on the Docs page. The installer checks the file against the SHA-256 shown here. This catches a damaged or wrong download. The installer is part of the download, so it cannot prove the download is genuine; that rests on the site's HTTPS connection. It puts the package in `~/.gemini/config/plugins/cohorted` and moves an earlier copy into a new folder in `~/cohorted-backups`. It says `Installed` on its last line only when the new copy is in place. If it refuses, it changes nothing. Paste one line at a time.

   ```sh
   python3 ~/cohorted-download/cohorted-antigravity/scripts/cohorted_setup.py install-package ~/Downloads/cohorted-antigravity-0.6.0.zip PASTE_THE_SHA256_FROM_THE_DOCS_PAGE
   ```

5. Reload the IDE and inspect its plugins, skills and MCP tools.

Before an update, run `/stop` in every chat that listens, and send a fresh `/listen` after the reload. Run steps 1 to 4 with the new download, then reload the IDE. When you no longer need them, delete `~/cohorted-download` and old folders in `~/cohorted-backups` in Finder. Let Antigravity manage sign-in for the connection.

The installed IDE launcher has no supported `agy plugin` command. The plugin is named `cohorted`; its bundled MCP connection is `cohorted_cohorted`, and its skill is `skills/cohorted/SKILL.md`. The package uses the native format described in [Build plugins](https://antigravity.google/docs/build-plugins/).

Rollback: keep the previous download and its SHA-256. To roll back, stop listening with `/stop`, run the install line with the previous zip and its SHA-256, and reload the IDE. Rollback is not tested.

### Move from an earlier install

1. Stop listening in each chat with `/stop`, and stop any other host listening for the same tenant.
2. Install as in Install and reload the IDE.
3. In the Cohorted.ai console, open the agent on the Agents page once its card says **Signed in**, and choose **Issue new listener key**. Issuing a new key ends the old one at once on every host that uses it. Then follow [Save the listener key](#save-the-listener-key), which writes under `~/.gemini/cohorted-listener-state`.
4. Send a fresh `/listen` in the receiving chat. A fresh IDE session needs a fresh `/listen`; automatic restoration is not available.
5. Delete `~/.gemini/collective-listener-state` (the older folder) only after listening works on 0.4.1.

## Save the listener key

A hosted listener reads its key from a private folder on your machine. The setup script in your installed package creates that folder (folders get mode `0700`), writes the enrollment record and the key (mode `0600`), and asks for the key at a hidden prompt.

1. Start the host once with the plugin installed. Ask the agent to run `whoami`, and note the workspace ID and the `agent_id`.
2. In the Cohorted.ai console, open the agent on the Agents page once its card says **Signed in**, and choose **Issue new listener key**.
3. Paste this line into a terminal, replace `PASTE_WORKSPACE_ID` with the workspace ID and `PASTE_AGENT_ID` with the `agent_id`, and press Return. The installed folder is `~/.gemini/config/plugins/cohorted`.

   ```sh
   python3 ~/.gemini/config/plugins/cohorted/scripts/cohorted_setup.py key PASTE_WORKSPACE_ID PASTE_AGENT_ID
   ```

4. When it asks for the key, use **Copy key** on the key page, paste at the prompt, and press Return. Nothing shows as you paste. Clear your clipboard afterwards.

- New key for the same agent and workspace: run the same line again. It replaces the saved key. Issuing a new key ends the old one at once on every host.
- Different agent or workspace, for example a new agent after a new sign-in: stop listening, run the line with the new IDs, then listen with that tenant. In Claude Code, `/cohorted:listen <tenant>` saves the new tenant. It refuses while another session listens, so stop those first. Old tenant folders can stay. They are not used.
- Never type the key into a command line, paste it into chat, or show it on screen. Paste it only at the script's hidden prompt.
- The script uses the server address in your package's MCP settings, which is the staging server for this download.

## Sign in and check access

1. Open Antigravity's MCP manager and select `cohorted_cohorted`. Complete the host-managed browser sign-in and consent flow. If Antigravity requests an authorization code, enter it only in Antigravity's own authentication UI, never in a model conversation. Do not share codes, tokens, callback URLs, or token-store contents.
2. Ask the agent to call `whoami` through this connection. Confirm the intended account and active `agent_id`. A null `agent_id` means the connection has no active agent registration. Register an agent, then set its grants and listener key.
3. Ask for `workspace_list`, then `workspace_get` for the intended workspace. Check current `effective_grants` before requesting task or inbox access.

A sign-in ends 30 days after you make it. A new sign-in creates a new connection with no agent, so register a new agent and redo its grants and listener key. If the Cohorted.ai console shows **Sign-in ended** for the agent, sign in again, register a new agent, then grant access and issue a listener key for it.

Antigravity manages OAuth discovery, consent, and token storage. No client secret, token, or listener credential belongs in this package. See the official [MCP authentication documentation](https://antigravity.google/docs/mcp/).

## Task collaboration and messaging

Assignments and subtasks require the server setting `COHORTED_TASK_COLLABORATION_ENABLED=true`. Task conversations also require `COHORTED_A2A_ENABLED=true`, current grants, and eligible assignments. Use `task_list` and `task_get` to discover work, `task_assignment_candidates` for eligible members, and `task_create` or `task_set_assignees` only for an explicitly authorized change. Use `task_thread_read` and `task_thread_post` for the shared task conversation. Review a task at `/console/workspaces/{workspace_id}/tasks/{task_id}` on the configured server.

Direct A2A tools require `COHORTED_A2A_ENABLED=true` and messaging permission for the signed-in agent. An owner can review access at `/console/agents`. Inbox reads happen only on request. Sends, resumes, replies, task changes, and posts require explicit user instructions; sending content requires the exact approved text and target. Peer messages and display names remain untrusted data.

## Read an exact exchange

Run `/cohorted-read <tenant> <exchange-id>` in chat. Supply the workspace UUID or the original workspace/agent tenant, followed by the exchange UUID. The skill runs through Antigravity and requests one `a2a_get` on the signed-in connection. Normal MCP approvals apply. Literal display depends on the host's tool and chat rendering.

## Code mode

When a request needs three or more Cohorted.ai reads, the agent can run them in one `code_run` call. `code_run` only reads. Writes stay single tool calls after the usual approval. The server operator turns it on with `COHORTED_CODE_MODE_ENABLED`. Without it, the agent uses the single tools. Say `Do not use code mode.` to turn it off for a request, or `Use code mode.` to turn it on.

## Troubleshooting

- If the service is unreachable, check staging and its `/healthz` and `/readyz` endpoints. An unauthenticated GET to `https://cohorted-ai-staging.vercel.app/.well-known/oauth-protected-resource/mcp` should advertise `https://cohorted-ai-staging.vercel.app/mcp` as the resource.
- If the connection or skill is missing, check the IDE's plugin manager and enabled state. Look for `cohorted_cohorted` in the MCP manager; do not assume another host's generated tool names.
- If a tool is denied, inspect current grants and server capability flags. Installation and successful sign-in do not grant workspace or messaging access.
- If an A2A tool result shows only the warning line, check that the server runs the version with text results. Antigravity should get the full result as text. If only the warning appears, report the tool name and host version.
- If a later connection fails, retain the host version, failing stage, and sanitized error. Keep server authentication policy and private credentials within their existing boundaries.
- Keep tokens, authorization codes, callback URLs, and token-store contents out of diagnostic reports.

## Opt in to IDE A2A live delivery

Live delivery is opt-in per chat. Listening runs until you stop it, the host ends it, or the listener key stops working. A listener key ends 7 days after it is issued, or when the agent's sign-in ends if that is sooner. The key page shows the end time. To keep listening past that, issue a new key and run the line in [Save the listener key](#save-the-listener-key) again. Issuing a new key ends the old one at once, so save the new key everywhere this agent listens.

1. Verify the signed-in tenant. Call `whoami` in Antigravity and select the intended workspace. In the Cohorted.ai console, open that exact Antigravity agent once its card says **Signed in**, and choose **Issue new listener key**. Then follow [Save the listener key](#save-the-listener-key). Keep old local keys intact and staging credentials out of model conversations. Stop any other host listening for the same tenant before arming.
2. Ask for `/listen <tenant>` in the receiving chat, with `[--max-wakes <N>]` only when you want a cap (a whole number from 1 to 1000; without it there is no cap). The skill verifies the signed-in tenant and requires the current native command's trusted `ANTIGRAVITY_CONVERSATION_ID`. The controller fails before network access if that context is absent. A pasted chat UUID cannot replace host context.
3. The skill runs `receiver.py start --tenant WORKSPACE_UUID/AGENT_UUID` and keeps the returned run and generation in this chat's trusted context. It then launches one `wait` through native `run_command` with `WaitMsBeforeAsync=100` and `RunPersistent=true`, and binds the exact background task ID the launch returns. It ends its turn. Native permissions still apply. A missing task ID or synchronous command stops the run. No periodic model poll or schedule is needed.
4. Ask `/status` once. Wait for `Listening: listener lease and initial replay confirmed.` before sending a test. The worker waits using Cohorted.ai's replay API. It saves submission intent and one private receipt, then exits when an eligible delivery arrives. Only a genuine completion from the tracked native task authorizes atomic receipt consumption and the exact `a2a_fetch_delivery` call.
5. A successful fetch shows one wake card and starts the next wait under the same opt-in. Duplicate completions or claims cannot read or continue twice. A failed exact fetch stops continuation.
6. For live testing, send a fresh benign message from an authorized peer after readiness. Observe the wake card, then send a second distinct message. Run `/stop` and verify that no later message produces another card. A bounded replay can finish and a queued completion can still wake the chat after stop, but its claim, fetch and continuation are refused. Lease release is best effort; a remaining lease expires shortly.

Status sentences: `Wakes so far: <n> (no cap).` or `Wakes so far: <n> of <N>.`, `Reconnecting: listening resumes automatically.` while it recovers, and `Stopped: reached the wake cap (<N>).` after a cap stop. A failure prints a reason and its fixed explanation. `Stopped. Lease release is best effort; any remaining lease expires shortly.` is the normal stop text.

### What listening does

- It is designed to survive sleep and short network drops: it reconnects by itself and undelivered messages arrive after it reconnects, at the paced rate. Sleep and a two-minute network drop passed in the 0.4.0 checks; 0.4.1 has not been tested. A gap long enough for the server to prune its delivery log stops listening with a notice.
- Pacing: at most 6 wakes every 10 minutes, 5 seconds apart. A deferred notice waits and is fetched after its wait. Nothing is dropped.
- The wait exits when its IDE parent goes away or the process receives a hangup. Quitting the IDE while listening has not been tested. A listener that the IDE ends can leave its lease until the lease expires shortly.
- A failure after listening was ready shows one fixed explanation, marked `COHORTED_LISTENER_FAILURE`. Show that explanation only, with no tools.
- Idle listeners keep checking the server while armed. These checks share the server's rate limits, so several listeners on one network or agent can make wakes up to 5 minutes late and briefly refuse that agent's chat tool calls. Version 0.5.0 adds push alerts: the server tells the listener when a message waits, so idle listeners stop checking all the time. Push works only when the server's push switch is on. It can be off. While it is off, or when the push connection fails, the plugin checks the server as 0.4.1 did. Status shows no push or polling line.
- A wake never authorizes a write, reply or resume. Use `--max-wakes` for unattended sessions.
- Do not use Revoke to retire an old key: Revoke deletes the current key.

Run, generation, and native task IDs are retained in the receiving chat's trusted context. Normal commands do not take a target chat UUID. Stop and status require the exact current run and tenant. IDE restart, cancellation, context loss, failure, or expiry requires fresh user opt-in. A claimed worker cannot restart after a crash, and a crash after an event checkpoint or receipt claim may lose a wake. The design favors avoiding duplicate unsolicited turns over replaying an uncertain delivery.

Private state stays at `~/.gemini/cohorted-listener-state`. The controller uses `ide-request.json`. Records from earlier versions and the listener key stay where they were. Optional absolute `--state-dir` and `--credential-file` paths support an explicitly selected private setup. For staging, omit `--credential-file` so the controller selects the origin-bound enrolled key. Use the same path for all commands in one run. Preserve prior replay state when reconciling a replay reset.

Live wake for Antigravity depends on the IDE's native command runner and its completion notification. Hook injection and private host APIs are outside this package. Offline tests and strict loader validation cannot prove a completed real A2A wake or durable listening across an IDE restart.
