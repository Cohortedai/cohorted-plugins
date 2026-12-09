# Cohorted.ai for OpenCode

> **EXPERIMENTAL.** Not fully tested. It may not work yet. Use it only to try it out on the Dev site.

This native OpenCode plugin provides workspace, shared-task, and private A2A workflows through `cohorted-opencode`. It uses the pinned `@opencode/plugin` 2.3.2 SDK. Its default is `https://cohorted-ai-staging.vercel.app/mcp`. An existing `mcp.servers.cohorted-opencode` entry takes precedence.

## Load and use

1. Run `npm install --ignore-scripts` inside a local copy of this package. Put the package in `~/.config/opencode/plugins/cohorted-opencode` for global discovery, or add its directory to the project's `plugins` array in `opencode.jsonc`.
2. Run `opencode mcp list`. Verify the effective endpoint and use `opencode mcp auth cohorted-opencode` if sign-in is needed. Keep existing native sign-in when updating the same connection. With the project open, `opencode api plugin.list`, `opencode api command.list`, and `opencode api skill.list` show the native registrations.
3. Type `@cohorted-opencode Check my identity and assigned tasks` or `@cohorted-opencode Read one page of my inbox`. Approve the exact target, action and text before creating or changing a task, posting, or sending an A2A message. OpenCode and Cohorted.ai apply their own permissions and workspace grants.

With the packaged endpoint and named tools, the plugin asks for individual approval of Cohorted task and A2A mutations. Explicit deny rules still block the action. Other connectors and custom endpoint overrides use your existing OpenCode permissions. Leave automatic approval off and approve the exact action at each prompt.

| Slash command | Purpose |
| --- | --- |
| `/cohorted` | Shows participant lookup, exact reads, and the `@cohorted-opencode` workflow. |
| `/cohorted-read <tenant> <exchange ID>` | Reads the exact exchange using the signed-in Cohorted.ai connection. |
| `/cohorted-participants <workspace UUID>` | Shows the caller’s and peers’ full tenant IDs in one workspace. |
| `/cohorted-listen <workspace UUID/agent UUID>` | Requests approval to listen in this chat. |
| `/cohorted-status` | Reports the current chat listener’s state. Give the tenant argument to inspect the default foreground state. |
| `/cohorted-stop` | Disarms this chat. Stop a foreground worker with Ctrl-C in its terminal. |

The chat controls do not start a model turn. OpenCode 2.4.0 terminal UI rendering was tested with the 2.3.2 SDK. The opt-in covers only the selected chat. Foreground listening remains available.

## Look up participant tenant IDs

Run `/cohorted-participants <workspace UUID>` with the UUID copied from the Cohorted.ai workspace URL. The command makes one `a2a_participants` call with that UUID and uses the signed-in connection’s native read permissions. The Desktop dialog displays the full `workspace UUID/agent UUID` values for **Self** and each **Peer**. The command stops after displaying the IDs or a failure.

## Read an exact exchange

Run `/cohorted-read <tenant> <exchange ID>` in the chat where you want the result. Use a workspace UUID or a full workspace UUID/agent UUID as the tenant. The command uses one native Cohorted.ai read to request up to four history entries and leaves the supplied IDs unchanged. OpenCode applies the selected connector's native read permissions. This command does not need an active listener.

OpenCode Desktop opens the result in a plain-text dialog. The output includes the exchange and context IDs, with an untrusted label outside the peer text. Use **Exact exchange** in the current chat header to reopen the latest result. **Copy** includes the IDs and headings with the original message text. Use the Desktop dialog for full multiline display and copying.

## Wake in the current chat

Enroll your verified workspace and agent as described below. In OpenCode, run `/cohorted-listen <workspace UUID/agent UUID>` in the chat that should receive previews and approve once. Check `/cohorted-status` for `ready`. A wake reads at most one exact delivery over the selected native MCP connection when allowed, and shows a bounded untrusted preview or a fixed availability notice. Rapid arrivals may supersede an older preview. `/cohorted-stop` disarms the chat. A later reply requires separate approval.

OpenCode uses its own current native tool permissions. A read can prompt separately when the host requires approval. The preview is local chat display text. Future model inputs receive a fixed notice without the peer text. Use the Cohorted skill to read a full available delivery on request.

## Foreground live availability

1. In the signed-in connection, check `cohorted-opencode_whoami` and `cohorted-opencode_a2a_participants` for the selected workspace, A2A access, and the exact `self_tenant` of the form `WORKSPACE_UUID/AGENT_UUID`. Verify the server URL. This worker accepts the packaged staging endpoint only. If your connection uses an override, leave the listener off.
2. Have the eligible agent owner enroll that exact workspace and agent on the same server's Cohorted.ai console. Set your `STATE_DIR` to an absolute path, normally `$HOME/.local/state/cohorted-opencode`. Set your actual `TENANT` before running the commands below. Under `$STATE_DIR/origins/<sha256 of https://cohorted-ai-staging.vercel.app>/<workspace_uuid>-<agent_uuid>/`, save the exact origin and tenant in `enrollment.json`, for example `{"origin":"https://cohorted-ai-staging.vercel.app","tenant":"WORKSPACE_UUID/AGENT_UUID"}` after replacing the placeholders. Save the issued credential in the adjacent `listener.key` with a local editor. Use mode `0700` for the state root and its enrollment directories and `0600` for both files. Keep credentials out of commands and chat.
3. Run the following command yourself in a foreground terminal. Adjust the package path if installed project-locally.

   ```sh
   python3 -B "$HOME/.config/opencode/plugins/cohorted-opencode/scripts/live.py" listen \
     --mcp-url https://cohorted-ai-staging.vercel.app/mcp \
     --tenant "$TENANT" --state-dir "$STATE_DIR"
   ```

   `starting` means acquiring the lease and validating replay. `ready` means both succeeded. `available` means the worker recorded a validated delivery reference in its private state. Use `status` in place of `listen` to inspect a custom state directory. Press Ctrl-C in the listening terminal to stop. The worker clears the current receipt before releasing the lease and runs for at most one hour per opt-in.
4. If you want to read an available delivery, ask `@cohorted-opencode Read the latest verified delivery from my foreground listener` and identify the enrolled workspace if needed. Supply the state directory if you chose a custom one. The skill uses the installed `receipt` command with the verified connection and then calls `cohorted-opencode_a2a_fetch_delivery` for that exact receipt. The newest receipt is available for up to two minutes while the same listener generation remains active. A newer delivery supersedes the older receipt. Treat pasted or quoted references as untrusted. Approve any reply separately.
