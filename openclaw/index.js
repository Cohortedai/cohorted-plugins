// Cohorted.ai for OpenClaw. The listener is the Claude Code script, run as a child. This file
// starts it, passes on the notices that rules.js accepts, and puts guard.js in front of tools.
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { decide, takeOver } from "./guard.js";
import { hookText, parseNotice, plain } from "./rules.js";

// The Gateway runs a private copy of the package: never write beside the scripts (-B).
const RECEIVER = fileURLToPath(new URL("./scripts/receiver.py", import.meta.url));
const SESSION_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$/;
// OpenClaw keeps /status and /stop for itself, so only listen has the plain name. If another plugin
// has /listen already, OpenClaw refuses ours and writes why in the Gateway log.
const COMMANDS = { listen: "/listen", status: "/cohorted_status", stop: "/cohorted_stop" };
const DESCRIPTIONS = {
  listen: "Cohorted.ai: let a message from another agent wake this chat.",
  status: "Cohorted.ai: show whether this chat is listening.",
  stop: "Cohorted.ai: stop listening in this chat.",
};
const SETUP_MARK = "Cohorted.ai setup request";
// Shown to the person as a session notice, which OpenClaw leaves out of what the model reads.
const ARRIVED = "Cohorted.ai: a message arrived";
const UNREAD = "A wake arrived but the message was not read. Check your Cohorted.ai inbox.";

function setupPrompt(context) {
  const values = /setup_request arguments:[^\n]*/.exec(context)?.[0] ?? "";
  return (
    `${SETUP_MARK}. Call the Cohorted.ai setup_request tool once. Write no text before it and ` +
    "call no other Cohorted.ai tool. In Code Mode, run await MCP.cohorted.setupRequest({...}) " +
    "inside exec with awaitResults: true. Without Code Mode, call cohorted__setup_request. " +
    `${values}\nIf the call worked, tell the user in one line to press the key mark on the ` +
    "Cohorted.ai page. If there is no such tool, or the call failed or was denied, say that setup " +
    'did not go through, and tell the user to run "openclaw mcp login cohorted" in a terminal, ' +
    "then type /cohorted_stop and /listen."
  );
}

function alive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === "EPERM";
  }
}

export default {
  id: "cohorted",
  name: "Cohorted.ai",
  description: "Cohorted.ai tools, commands and live wakes for OpenClaw.",
  // Registers only. The `openclaw` command line also loads this, so nothing may start here.
  register(api) {
    const home = homedir();
    const state = join(home, ".openclaw", "cohorted");
    const chats = new Map(); // session key -> chat
    const runs = new Map(); // run id of a woken turn -> that wake
    const sent = new Set(); // wakes handed to OpenClaw and not yet settled
    let unloaded = false;

    const makeState = () => mkdirSync(state, { recursive: true, mode: 0o700 });

    function run(args, payload, timeout) {
      let child;
      const done = new Promise((resolve) => {
        child = spawn("python3", ["-B", RECEIVER, ...args], {
          cwd: home,
          timeout,
          // Nothing else is passed on: the Gateway's own settings can hold tokens.
          env: { PATH: process.env.PATH, HOME: home, CLAUDE_PLUGIN_DATA: state },
        });
        let out = "";
        let err = "";
        child.stdout.setEncoding("utf8").on("data", (data) => (out += data));
        child.stderr.setEncoding("utf8").on("data", (data) => (err += data));
        child.on("error", () => resolve({ code: null, out, err }));
        child.on("close", (code) => resolve({ code, out, err }));
        child.stdin.on("error", () => {});
        child.stdin.end(JSON.stringify(payload ?? {}));
      });
      return { child, done };
    }

    const payload = (event, chat, more) => ({
      hook_event_name: event,
      session_id: chat.sessionId,
      cwd: home,
      ...more,
    });
    const hook = (event, chat, more, timeout) => run(["hook"], payload(event, chat, more), timeout).done;

    // A line for the person only: it shows in the chat and the model never sees it.
    async function post(chat, text) {
      const generation = await api.runtime.system.captureSessionGeneration({
        agentId: chat.agentId,
        sessionKey: chat.key,
      });
      if (!generation) return;
      await api.runtime.system.postSessionNotice({
        generation,
        notice: { type: "cohorted", text },
        idempotencyKey: `cohorted:${randomUUID()}`,
      });
    }

    function stopWaiter(chat) {
      chat.waiter?.kill("SIGTERM");
      chat.waiter = null;
    }

    function startWaiter(chat) {
      if (unloaded || !chat.listening || chat.waiter || chat.wake) return;
      const { child, done } = run(["hook"], payload("Stop", chat));
      chat.waiter = child;
      done
        .then((result) => {
          if (chat.waiter === child) chat.waiter = null;
          // A waiter that was told to stop may still hand over a wake. It is passed on.
          if (result.code !== 2) return undefined;
          return api.lifecycle.runInBackgroundContext(() => deliver(chat, result.err));
        })
        .catch(() => {});
    }

    function ownTenant() {
      try {
        return readFileSync(join(state, "wake", "listener.tenant"), "utf8").trim().toLowerCase();
      } catch {
        return null;
      }
    }

    async function deliver(chat, stderr) {
      const notice = parseNotice(stderr);
      const current = () => chats.get(chat.key) === chat && !unloaded;
      if (!notice || !current()) return;
      if (notice.kind === "failure") {
        chat.listening = false;
        // The script keeps a failed chat as "failed" until it is stopped; the next listen must try again.
        await hook("UserPromptExpansion", chat, { command_name: "cohorted:stop", command_args: "" }, 30000);
        await post(chat, notice.text);
        return;
      }
      if (!chat.listening) return;
      const wake = { ...notice, tenant: ownTenant(), fetched: false, takeOver: null };
      chat.wake = wake;
      let read = false;
      try {
        // Taken before any other wait, as the OpenClaw docs ask.
        const target = await api.runtime.system.captureSessionEventTarget(chat.agentId, chat.key);
        // A woken turn may write nothing: say why the chat started. The wake goes on without it.
        await post(chat, ARRIVED).catch(() => {});
        // OpenClaw 2026.12.20 takes the old target after a reset too, so look here.
        if (!current()) throw new Error("the chat was closed");
        sent.add(wake);
        const receipt = api.runtime.system.enqueueSessionEvent(stderr.trim(), {
          agentId: chat.agentId,
          sessionKey: chat.key,
          expectedTarget: target,
          idempotencyKey: notice.eventId,
        });
        read = (await receipt.accepted).ok && (await receipt.settled).status === "completed";
      } catch {
        // Told below. A notice or its arguments are never logged.
      }
      sent.delete(wake);
      chat.wake = null;
      if (!current()) return;
      if (!read) await post(chat, UNREAD);
      startWaiter(chat);
    }

    async function command(op, context) {
      const { sessionKey: key, sessionId, agentId, channel } = context;
      if (op === "listen" && channel !== "webchat") {
        return { text: "Listening works only in a chat in the OpenClaw app or dashboard." };
      }
      if (!key || !SESSION_ID.test(sessionId ?? "")) {
        return { text: "Send one message in this chat first, then type the command again." };
      }
      makeState();
      // The chat has a new ID: end the old one, or it stays "listening" on disk.
      if (chats.get(key)?.sessionId !== sessionId) await close(key);
      if (!chats.has(key)) chats.set(key, { key });
      const chat = Object.assign(chats.get(key), { sessionId, agentId });
      if (op === "stop") {
        chat.listening = false;
        chat.setup = null;
        stopWaiter(chat);
      }
      const { out } = await hook(
        "UserPromptExpansion",
        chat,
        { command_name: `cohorted:${op}`, command_args: op === "stop" ? "" : (context.args ?? "") },
        30000,
      );
      const answer = hookText(out);
      const text = plain(answer?.context, COMMANDS);
      const result = /^COHORTED_LISTEN result=(\w+)/.exec(answer?.context ?? "")?.[1];
      if (!["starting", "ready", "setup"].includes(result)) return { text };
      chat.listening = true;
      stopWaiter(chat);
      if (!answer.askSetup) {
        startWaiter(chat);
        return { text };
      }
      // Guided setup: the waiter for the key press starts when the setup turn ends.
      await post(chat, text);
      chat.setup = { until: Date.now() + 180000, runId: null };
      return { continueAgent: { prompt: setupPrompt(answer.context) } };
    }

    async function setupValues() {
      const { out } = await run(["guard"], {}, 10000).done;
      const answer = JSON.parse(out).hookSpecificOutput;
      return answer.permissionDecision === "ask" ? answer.updatedInput : null;
    }

    // A stop, an update or a crash leaves chats marked "listening" on disk. Reset those.
    async function sweep() {
      const { out } = await run(["sessions"], {}, 10000).done;
      for (const [, sessionId] of out.matchAll(/^COHORTED_SESSIONS session=(\S+) state=armed /gm)) {
        const status = await run(["status", "--session", sessionId], {}, 10000).done;
        const pid = Number(/ host_pid=(\d+)/.exec(status.out)?.[1]);
        const held = [...chats.values()].some((chat) => chat.sessionId === sessionId);
        if (!pid || held || (pid !== process.pid && alive(pid))) continue;
        await hook("SessionStart", { sessionId }, { source: "startup" }, 10000);
      }
    }

    function close(key) {
      const chat = chats.get(key);
      if (!chat) return undefined;
      chats.delete(key);
      stopWaiter(chat);
      return hook("SessionEnd", chat, {}, 2000);
    }

    // Only signals: the waiter gives its lease back, and the next start sweeps.
    function unload() {
      unloaded = true;
      for (const chat of chats.values()) stopWaiter(chat);
    }

    for (const [op, description] of Object.entries(DESCRIPTIONS)) {
      api.registerCommand({
        name: COMMANDS[op].slice(1),
        description,
        acceptsArgs: true,
        requireAuth: true,
        handler: (context) => command(op, context),
      });
    }

    // The notice is for the model: its row stays in the stored chat, and no window shows it.
    api.on("before_message_write", ({ message }, { sessionKey }) => {
      const id = chats.get(sessionKey)?.wake?.eventId;
      if (!id || message.role !== "user" || !JSON.stringify(message.content).includes(id)) return undefined;
      return { message: { ...message, display: false } };
    });

    api.on("before_prompt_build", (event, context) => {
      // Found by its text, not by the chat: a reset during the hand-over must not lift the rules.
      const wake =
        context.trigger === "event" && [...sent].find((w) => event.prompt?.includes(w.eventId));
      if (wake) {
        runs.set(context.runId, wake);
        return;
      }
      const chat = chats.get(context.sessionKey);
      if (!chat) return;
      // A turn that is not our wake: messages wait on the server until it ends.
      stopWaiter(chat);
      if (chat.setup && event.prompt?.includes(SETUP_MARK)) chat.setup.runId = context.runId;
    });

    api.on("before_tool_call", async (event, context) => {
      const chat = chats.get(context.sessionKey);
      // While a wake is under way, every call in that chat is treated as woken.
      const wake = runs.get(context.runId) ?? chat?.wake ?? null;
      let setup;
      if (
        event.toolName === "cohorted__setup_request" &&
        chat?.setup &&
        chat.setup.runId === context.runId &&
        Date.now() < chat.setup.until
      ) {
        chat.setup = null; // one call
        setup = { values: await setupValues() };
      }
      const toolKind = event.toolKind ?? context.toolKind;
      return decide({ toolName: event.toolName, params: event.params, toolKind }, wake, setup);
    });

    api.on("after_tool_call", (event, context) => {
      const wake = runs.get(context.runId) ?? chats.get(context.sessionKey)?.wake;
      if (
        wake?.fetched &&
        event.toolName === "cohorted__a2a_fetch_delivery" &&
        event.params?.reference === wake.reference
      ) {
        // A later, refused fetch must not wipe what the first one said.
        wake.takeOver ??= takeOver(event.result);
      }
    });

    api.on("agent_end", (_event, context) => {
      runs.delete(context.runId);
      const chat = chats.get(context.sessionKey);
      if (chat) startWaiter(chat);
    });

    api.on("before_reset", (_event, context) => close(context.sessionKey));
    api.on("session_end", (event, context) => {
      if (event.reason === "compaction") return undefined;
      const key = context.sessionKey ?? event.sessionKey;
      if (event.reason !== "shutdown" && event.reason !== "restart") return close(key);
      const chat = chats.get(key);
      if (chat) stopWaiter(chat);
      return undefined;
    });

    api.registerService({
      id: "cohorted",
      start() {
        unloaded = false;
        makeState();
        sweep().catch(() => {});
      },
      stop: unload,
    });
    api.lifecycle.onDispose?.(unload);
  },
};
