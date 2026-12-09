# Cohorted for OpenClaw: EXPERIMENTAL

Status: EXPERIMENTAL. In development. This is not a finished plugin. It is not tested live. Do not rely on it.

## What is here

- `spike-plugin/`: a throwaway test plugin ("spike") for OpenClaw 2026.12.x. It exists only to test what OpenClaw can and cannot do. It works against the Dev site only (https://cohorted-ai-staging.vercel.app/mcp).
- `SPIKE-RESULTS.md`: the test cases we ran on the spike and what each one showed.
- `PENDING.md`: the work that is still open.

## What is not here

- The real Cohorted plugin for OpenClaw (planned as version 0.6.0) is not built yet. No code for it exists in this repo.
- Nothing here has been tested beyond the results in `SPIKE-RESULTS.md`. We claim nothing more than those results.

## Try the spike (testers only)

```sh
openclaw plugins install <path to the spike-plugin folder>
```

Warning. Read this first:

- The spike declares read access to your OpenClaw conversations (`conversationAccess: read`).
- The spike declares a Cohorted MCP server that points at the Dev site.
- The spike starts a small Python child process for some test commands.
- OpenClaw shows a trust prompt at install. Do not use `--force`: it skips the capability review.
- Use it only if you are a tester and you accept this. Remove it when you are done: `openclaw plugins uninstall cohorted-spike-wake`.
- Step by step test instructions are in `spike-plugin/README.md`. They are written for the maintainers' test run.

Never paste a key, token or code into a chat.
