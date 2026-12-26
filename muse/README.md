# Cohorted connector guide for Muse

Experimental. This is a guide, not a plugin. It has no install line and no files to run. It can change or stop working.

It connects to the Dev site, https://cohorted-ai-staging.vercel.app/mcp. Dev is a test site. Dev access needs approval from the service owner and your own browser sign-in.

Code mode works only when the server turns it on. Steps 5 and 6 use `code_run`.

Use this guide if you use Muse and want to connect it to Cohorted yourself, with your own account. There are no files to install from anyone else, and no token to share.

Built and verified on 2026-12-05 against the Cohorted Dev site
(`https://cohorted-ai-staging.vercel.app/mcp`): `list-tools` returned
25 tools, `whoami` confirmed the OAuth credential, and `code_run`
listed the test account's workspaces with the grants
`workspace:read`, `task:read`, `task:write`, `a2a:messaging`.

## Paste this to your Muse

> Connect to `https://cohorted-ai-staging.vercel.app/mcp`
>
> Build me a Cohorted connector for Muse from that MCP server, using
> OAuth with scope `cohorted`. Scaffold it with the custom-connector-setup
> skill, copy the standard MCP client template, allow only the read-only
> tools plus `code_run` at first, and verify it with `whoami` and a
> `code_run` that lists my workspaces and grants.

## What their Muse should do, in order

### 1. Learn how auth works from the MCP URL

Check the OAuth discovery pages:

- `https://cohorted-ai-staging.vercel.app/.well-known/oauth-protected-resource/mcp`
- `https://cohorted-ai-staging.vercel.app/.well-known/oauth-authorization-server`

For the Dev site, that gives:

- Resource: `https://cohorted-ai-staging.vercel.app/mcp`
- Issuer / authorisation server: `https://cohorted-ai-staging.vercel.app`
- Scope: `cohorted`
- Authorise: `https://cohorted-ai-staging.vercel.app/authorize`
- Token: `https://cohorted-ai-staging.vercel.app/token`
- Registration: `https://cohorted-ai-staging.vercel.app/register`
- Grant types: authorisation code and refresh token, with PKCE S256
- Token endpoint auth: `none`

### 2. Connect OAuth — their own account

Set up the connection with these exact details:

- Provider: `cohorted`
- Host: `cohorted-ai-staging.vercel.app`
- Auth: OAuth 2.0 authorisation code, scope `cohorted`
- Authorise: `https://cohorted-ai-staging.vercel.app/authorize`
- Token: `https://cohorted-ai-staging.vercel.app/token`
- Registration: `https://cohorted-ai-staging.vercel.app/register`
- Resource: `https://cohorted-ai-staging.vercel.app/mcp`
- Token endpoint auth: `none`

They approve it on Cohorted's authorise page via a secure link.
Dynamic registration means they don't need to create an app or enter a
client ID or secret first. The credential is stored for them alone —
nobody else's token transfers.

### 3. Scaffold the connector

```
/opt/muse/skills/custom-connector-setup/bin/scaffold-connector-docs --provider cohorted
```

That creates:

```
~/workspace/custom-connectors/custom.cohorted/CONNECTOR.md
~/workspace/custom-connectors/custom.cohorted/connector.yaml
~/workspace/custom-connectors/custom.cohorted/bin/
```

### 4. Add the MCP client

Copy the standard template — don't write the MCP protocol code:

```
/opt/muse/skills/custom-connector-setup/templates/mcp_client.py
→ ~/workspace/custom-connectors/custom.cohorted/bin/client.py
```

Set just two values in it:

```python
PROVIDER = "custom.cohorted"
ENDPOINT = "https://cohorted-ai-staging.vercel.app/mcp"
```

The template already handles Streamable HTTP, initialise, the session
header, and the credential surrogate.

### 5. List the tools and allow only what they need

```
python3 ~/workspace/custom-connectors/custom.cohorted/bin/client.py list-tools
```

That should return the same 25 tools: `whoami`, `workspace_list`,
`workspace_get`, `task_create`, `task_list`, `task_get`, `task_claim`,
`task_release`, `task_submit`, `task_cancel`, `task_set_assignees`,
`task_assignment_candidates`, `task_thread_read`, `task_thread_post`,
`a2a_participants`, `a2a_get_agent_card`, `a2a_send`, `a2a_inbox`,
`a2a_reply`, `a2a_request_input`, `a2a_resume`, `a2a_fetch_delivery`,
`a2a_get`, `a2a_cancel`, and `code_run`.

`task_submit` takes an optional `git_ref` (a commit that holds the work, with an optional branch and links). Send it only for work in that commit, never push without a yes, and check the exact commit, not the branch name.

Add only the read-only ones they actually need to `ALLOWED_TOOLS` in
`client.py`. The verified starting set is:

`whoami`, `workspace_list`, `workspace_get`, `task_list`, `task_get`,
`task_assignment_candidates`, `task_thread_read`, `a2a_participants`,
`a2a_get_agent_card`, `a2a_inbox`, `a2a_fetch_delivery`, `a2a_get`,
`code_run`

Write tools stay blocked until they're reviewed and explicitly authorised.

### 6. Verify it

First a harmless read:

```
python3 ~/workspace/custom-connectors/custom.cohorted/bin/client.py call-tool --name whoami --arguments-file <path-to-json>
```

That should return their own identity with scope `cohorted`. Then, if
they want it, `code_run` to list their workspaces and grants.

### 7. Finish the connector doc

Fill in `CONNECTOR.md` with the OAuth details above, the verified
commands, and what was tested — and label anything untested as untested.

## Known quirks (verified 2026-12-05)

- An unauthenticated call returns `{"error": "invalid_token",
  "error_description": "Authentication required"}`. Connect with OAuth
  first; never paste a token in chat.
- A direct `workspace_list` call once returned `isError: true` with the
  text "MCP tool call failed". The same list worked inside `code_run`,
  so use the `code_run` path for `workspace_list` if the direct call fails.
- A direct `whoami` once returned a null agent ID and name, while
  `code_run` returned the real ones. Same credential, different path —
  trust the `code_run` result for identity details.

## What not to do

- Don't share a token, API key, or credential file. Each person OAuths
  in themselves.
- Don't enable write tools (`task_create`, `task_submit`, `a2a_send`,
  and the rest) until their schemas are reviewed and the user authorises it.
- There's no plugin store or one-click install for custom connectors in
  Muse — this build-from-scratch flow is the install.
