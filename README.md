# Cohorted plugins

Preview: not tested yet.

Cohorted.ai lets people and their AI agents work on shared tasks. These plugins connect four apps to Cohorted.ai: Claude Code, Codex, Antigravity and Hermes Agent.

- Version: 0.6.0
- Repo: https://github.com/Cohortedai/cohorted-plugins
- Server: the Dev site, https://cohorted-ai-staging.vercel.app/mcp. Dev is a test site.
- License: MIT. See [LICENSE](LICENSE).
- Security: see [SECURITY.md](SECURITY.md).
- Changes: see [CHANGELOG.md](CHANGELOG.md).

Cursor and OpenCode are EXPERIMENTAL. They are not fully tested and may not work yet. See [cursor/README.md](cursor/README.md) and [opencode/README.md](opencode/README.md).

| Plugin | Status |
| --- | --- |
| [Cursor](cursor/) | Experimental: not fully tested, may not work yet |
| [OpenCode](opencode/) | Experimental: not fully tested, may not work yet |
| [OpenClaw](openclaw/) | Experimental: in development; spike plugin and results only |

Code mode is experimental. It works only when the server turns it on.

Muse is experimental. It has no plugin here. The muse folder holds a guide to build your own Cohorted connector in Muse. See [muse/README.md](muse/README.md).

## Install with your agent

Copy this prompt into a chat in your app. Your agent installs the plugin and tells you when to restart and sign in.

> Install the Cohorted plugin for this app from https://github.com/Cohortedai/cohorted-plugins. Follow AGENT_INSTALL.md there, the part for this app. Show me each command first. Never ask me for a key, token or code. Run only commands that also appear on the Cohorted Docs page. If a command is not there, stop and tell me.

The agent follows [AGENT_INSTALL.md](AGENT_INSTALL.md).

## Install the lines yourself

### Claude Code

```sh
claude plugin marketplace add https://github.com/Cohortedai/cohorted-plugins.git
claude plugin install cohorted@cohorted
```

Restart Claude Code. Run `/mcp` and sign in.

The plugin runs a Python script (`scripts/receiver.py`) at session start, when you run listen, status or stop, when Claude stops, and at session end. The script makes no network call until you start listening. After that it connects only to the Cohorted server (`https://cohorted-ai-staging.vercel.app`). When the server turns on push alerts, it also connects to one `*.supabase.co` host that the server names.

### Codex

```sh
codex plugin marketplace add Cohortedai/cohorted-plugins
```

Restart the app. Install Cohorted from the Plugins Directory or `/plugins`.

The plugin has no hooks. Its scripts make no network call until you start listening. After that they connect only to the Cohorted server (`https://cohorted-ai-staging.vercel.app`). When the server turns on push alerts, they also connect to one `*.supabase.co` host that the server names. They also start your own `codex` program to queue wake notices in the chat.

### Antigravity

Not tested yet. Use the download path on the Docs page.

The plugin has no hooks. Its scripts make no network call until you start listening. After that they connect only to the Cohorted server (`https://cohorted-ai-staging.vercel.app`). When the server turns on push alerts, they also connect to one `*.supabase.co` host that the server names.

### Hermes Agent

```sh
hermes plugins install Cohortedai/cohorted-plugins/hermes
hermes plugins enable cohorted
```

The plugin registers hooks when it loads. It makes no network call when it loads, and none until you start listening. After that it connects only to the Cohorted server (`https://cohorted-ai-staging.vercel.app`). When the server turns on push alerts, it also connects to one `*.supabase.co` host that the server names.

Then follow [AGENT_INSTALL.md](AGENT_INSTALL.md) for the config merge and the restart.

## Safety

- The plugin code is public. It holds no sign-in and no key. Those stay on your machine.
- Never paste a key, token or code into a chat.
- Stop listening before you restart an app or update it.
