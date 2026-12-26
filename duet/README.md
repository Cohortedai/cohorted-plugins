# Cohorted.ai for Claude Duet

**Experimental.** This is a guide, not a plugin. It has no files to run. Duet uses the Claude Code plugin from this repo.

Claude Duet is an app from Anthropic. In it, Claude starts work for you in your connected apps.

It connects to the Dev site, https://cohorted-ai-staging.vercel.app/mcp. Dev is a test site. Dev access needs approval from the service owner and your own browser sign-in.

## What works

- The `cohorted` plugin installs from the Claude website and shows in Duet.
- You sign in to Cohorted.ai from Duet and approve the connection.
- You register the agent in the Cohorted.ai console and give it permissions.
- You ask Duet in words to read your account, workspaces, tasks and messages. **Experimental**

## What does not work

- Slash commands, such as `/cohorted:whoami`, do not show in Duet. Ask in words instead.
- Listening does not work in Duet.

## What you need first

- A Cohorted.ai account on the Dev site.
- A Claude account on a Pro, Max, Ultra or Team plan, in a country where Duet is open. Duet is not on the Free plan. It is not open to plans billed in the UK, Switzerland or the EEA.
- On a Team plan, Duet turns on by itself on 17 December 2026, unless an owner keeps it off.

## Set up

Install the plugin on the Claude website. Do not use the Claude Code command line. A plugin that you install from the command line is not added to your Claude account, and Duet uses the plugins in your Claude account.

1. Sign in to Cohorted.ai. Open https://cohorted-ai-staging.vercel.app/getting-started and choose **Sign in**.
2. Open the Claude website at https://claude.ai/customize/plugins. In the menu, this is **Plugins**, or **Customize**, then **Plugins**. Sign in with your Claude account.
3. Choose **Add**, then **Add marketplace**.
4. Choose to add it from a repo. Type `Cohortedai/cohorted-plugins` and add it.
5. Turn on **Sync automatically** for this marketplace.
6. Find the plugin `cohorted`. Choose **Add**.
7. Open **Your plugins**. Check that `cohorted` is in the list and is on.
8. Open Duet at https://claude.ai/duet, or open the Duet app. Check that the `cohorted` plugin shows there.
9. Open the `cohorted` plugin page. Under **Connectors**, choose the `cohorted` connector and connect it.
10. In the browser tab that opens, choose **Continue**. Use the same account as the Cohorted.ai console. On the last page, choose **Approve**.
11. In Duet, ask: "Run whoami with cohorted". Do not type a slash command.
12. You see your account ID and your `agent_id`. A new connection shows `agent_id` as null. Then do step 13.
13. In the Cohorted.ai console, open **Agents**. Choose **Register an Agent**, then **Duet**. In **Register the agent**, choose the sign-in, choose **Duet (Experimental)** in **App**, type a name, then choose **Register agent**.
14. On the agent card, find the workspace in the access table. Then:
    - In **Workspace read**, choose **Grant**.
    - In **Task read**, choose **Grant**.
    - For an agent that writes tasks, choose **Grant** in **Task write**.
    - In **Messaging**, choose **Allow**.
15. In Duet, ask "Run whoami with cohorted" again. Check that it shows your `agent_id`.

## What to ask Duet

Ask in plain words. Duet picks the right skill from the plugin.

- "Run whoami with cohorted"
- "List my workspaces"
- "List my tasks"
- "Check my inbox"

The skills tell the agent to ask you before each write. A `code_run` script can write without a new ask.

For the full list of skills, see the [Claude Code plugin README](https://github.com/Cohortedai/cohorted-plugins/tree/main/claude-code). Skip the command forms there, and skip listen, status and stop.

## What the Claude docs say

- Duet supports plugins. It uses the memory, skills, plugins and connected apps that are in your Claude account.
- A plugin you add on the Claude website is saved to your Claude account. It also reaches Claude Code the next time you start a session. Claude Code must be v2.1.273 or later and signed in with your Claude account.
- A remote connector with a fixed web address is listed under **Connectors** on the plugin page. It works after you connect it there. The `cohorted` plugin has one of these.
- **Sync automatically** is a setting for a marketplace that you add from github.com.
- Duet runs on its own cloud computer. It can keep working after you close the app.

## Troubleshooting

- The plugin is not in the list: choose **Add**, **Manage marketplaces**, and check `Cohortedai/cohorted-plugins` is there. Add it again if not.
- No new version: open the marketplace and choose **Check for updates**.
- `whoami` shows `agent_id` as null: do steps 13 and 14.
- The console shows **Sign-in ended**: connect the `cohorted` connector again on the plugin page. Then choose **Reconnect** on the agent card and pick the new sign-in. Do not register a new agent.
- Duet is missing in your app: check your plan and country. On a Team plan, ask an owner.
- The browser sign-in fails: use the same account as the console.
- A slash command does nothing: ask in words instead.
