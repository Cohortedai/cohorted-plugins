// Cohorted.ai for OpenCode: the connection, skills, commands, approval rules and the wake waiter.
// The scripts hold the network and key logic. This file passes on only their fixed, checked text.
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { chmod, mkdir, readdir, readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Plugin, Skill } from "@opencode/plugin";
import { codeRunWrites, hookText, parseNotice, plain, READ_TOOLS } from "./rules.js";

const RECEIVER = fileURLToPath(new URL("./scripts/receiver.py", import.meta.url));
const SETUP = fileURLToPath(new URL("./scripts/cohorted_setup.py", import.meta.url));
const STATE = join(homedir(), ".local", "state", "cohorted-opencode");
const CHAT_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$/;
const COMMANDS = { listen: "/cohorted:listen", status: "/cohorted:status", stop: "/cohorted:stop" };
const CONTROLS = {
  listen: "Let a message from another agent wake this chat.",
  status: "Say whether this chat is listening for Cohorted.ai messages.",
  stop: "Stop listening for Cohorted.ai messages in this chat.",
};
// In a chat that a message woke, only these run without a question (and Cohorted's own rules).
const FREE = new Set(["read", "glob", "grep", "question", "skill"]);
const ASK = { action: "cohorted_*", resource: "*", effect: "ask" };
const UNREAD = "A wake arrived but the message was not read. Check your Cohorted.ai inbox.";

// One object per OpenCode process: it outlives a plugin reload and is shared by every open folder.
const shared: any = ((globalThis as any).__cohortedOpencode ??= {
  chats: new Map(), // chat ID -> { folder, waiter }
  running: new Set(), // chats with a turn in progress
  woken: new Set(), // chats that a wake reached and that the person has not typed in since
  ours: new Set(), // agents that got the plugin's permission rules
  ownCalls: new Set(), // the plugin's own setup_request calls
  swept: null,
});

// The child gets these three settings only: the app's own environment can hold tokens.
function run(args: string[], input: string, timeout: number, started?: (child: any) => void) {
  return new Promise<{ code: number | null; out: string; err: string; child: any }>((resolve) => {
    const env = { PATH: process.env.PATH, HOME: homedir(), CLAUDE_PLUGIN_DATA: STATE };
    const child = spawn("python3", ["-B", RECEIVER, ...args], { env, timeout });
    started?.(child);
    let out = "";
    let err = "";
    child.stdout.on("data", (data) => (out += data));
    child.stderr.on("data", (data) => (err += data));
    child.stdin.on("error", () => {});
    child.on("error", () => resolve({ code: null, out: "", err: "", child }));
    child.on("close", (code) => resolve({ code, out, err, child }));
    child.stdin.end(input);
  });
}

const hook = (payload: object, timeout: number) => run(["hook"], JSON.stringify(payload), timeout);

shared.rulesSent ??= new Map(); // chat ID -> the inbox rules text that the chat holds

const forget = (id: string) =>
  [shared.chats, shared.running, shared.woken, shared.rulesSent].forEach((set) => set.delete(id));

const alive = (pid: number) => {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error: any) {
    return error.code === "EPERM";
  }
};

// After a restart, chats of a dead OpenCode process are still marked as listening on disk.
async function sweep(folder: string) {
  const { out } = await run(["sessions"], "", 10_000);
  for (const [, id, state] of out.matchAll(/^COHORTED_SESSIONS session=(\S+) state=(\S+)/gm)) {
    if (state !== "armed" || shared.chats.has(id)) continue;
    const status = await run(["status", "--session", id], "", 10_000);
    const pid = Number(/\bhost_pid=(\d+)/.exec(status.out)?.[1]);
    if (pid && (pid === process.pid || !alive(pid))) {
      await hook({ hook_event_name: "SessionStart", session_id: id, cwd: folder, source: "startup" }, 10_000);
    }
  }
}

const matches = (pattern: string, action: string) =>
  new RegExp(
    "^" + pattern.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".") + "$",
  ).test(action);

const isAsk = (rule: any) =>
  rule.action === ASK.action && rule.resource === ASK.resource && rule.effect === ASK.effect;

export default Plugin.define({
  id: "cohorted",
  async setup(ctx: any) {
    const folder = ctx.location.directory;
    await mkdir(STATE, { recursive: true, mode: 0o700 });
    await chmod(STATE, 0o700);
    const url = JSON.parse(await readFile(new URL("./mcp.json", import.meta.url), "utf8")).mcpServers.cohorted.url;

    let otherConnection = false;
    await ctx.mcp.transform((editor: any) => {
      const own = editor.get("cohorted");
      otherConnection = !!own && (own.type !== "remote" || own.url !== url || !!own.disabled);
      if (!own) editor.set("cohorted", { type: "remote", url, codemode: false, oauth: { scope: "cohorted" } });
    });

    const root = new URL("./skills/", import.meta.url);
    const folders = (await readdir(root, { withFileTypes: true })).filter((entry) => entry.isDirectory());
    const skills = await Promise.all(
      folders.map(async ({ name }) => {
        const path = new URL(`${name}/SKILL.md`, root);
        const [, front, content] = /^---\n([\s\S]*?)\n---\n([\s\S]*)$/.exec(await readFile(path, "utf8"))!;
        return {
          id: Skill.ID.make(`cohorted:${name}`),
          name: Skill.Name.make(`cohorted:${name}`),
          description: /^description: (.*)$/m.exec(front)![1],
          path: Skill.Info.fields.path.make(fileURLToPath(path)),
          content: content.trim(),
          autoinvoke: !/^disable-model-invocation: true$/m.test(front),
        };
      }),
    );
    await ctx.skill.transform((editor: any) => skills.forEach((skill) => editor.add(skill)));

    // The desktop window shows one line for each notice and cuts it at the edge: wrap at words,
    // but never a command to copy.
    const say = async (sessionID: string, text: string) => {
      let last: any;
      for (const line of text.match(/^(?:cd|python3) .*|[^\s\n].{0,89}(?=\s|$)|\S+/gm) ?? []) {
        last = await ctx.session.synthetic({ sessionID, text: line, description: line, resume: false });
      }
      return last;
    };

    // True when the chat no longer exists. It is then closed and forgotten.
    const dropIfGone = async (id: string) => {
      try {
        await ctx.session.get({ sessionID: id });
        return false;
      } catch (error: any) {
        if (!/not ?found/i.test(`${error?._tag} ${error?.message ?? error}`)) return false;
      }
      forget(id);
      await hook({ hook_event_name: "SessionEnd", session_id: id }, 2000);
      return true;
    };

    // The waiter: one script per listening chat that stays until a message arrives.
    // `replace` starts a new one anyway; the script then ends the older one by itself.
    const arm = async (sessionID: string, replace = false) => {
      const chat = shared.chats.get(sessionID);
      if (!chat || (chat.waiter && !replace)) return;
      const payload = JSON.stringify({ hook_event_name: "Stop", session_id: sessionID, cwd: folder });
      const { code, err, child } = await run(["hook"], payload, 0, (started) => (chat.waiter = started));
      if (chat.waiter === child) chat.waiter = null;
      const notice = code === 2 ? parseNotice(err) : null;
      if (!notice) return;
      const busy = shared.running.has(sessionID);
      try {
        if (notice.kind === "failure") {
          // The script keeps a failed chat as "failed" until it is stopped; the next listen must try again.
          await control("stop", sessionID, "", true);
          return await say(sessionID, notice.text);
        }
        shared.woken.add(sessionID);
        shared.running.add(sessionID);
        // A model may skip the skill that the notice names, and then shows no card. A plugin cannot
        // load a skill, so the inbox rules go with the chat's first wake, and again after an update.
        const rules = skills.find((skill) => skill.name === "cohorted:inbox")!.content;
        await ctx.session.synthetic({
          sessionID,
          text: err.trimEnd() + (shared.rulesSent.get(sessionID) === rules ? "" : `\n\n${rules}`),
          description: "Cohorted.ai: a message arrived",
          resume: true,
          delivery: "steer",
        });
        shared.rulesSent.set(sessionID, rules);
      } catch {
        if ((await dropIfGone(sessionID)) || notice.kind === "failure") return;
        if (!busy) shared.running.delete(sessionID);
        await say(sessionID, UNREAD).catch(() => {});
        void arm(sessionID);
      }
    };

    // Guided setup: the plugin sends the waiting key's values itself, with OpenCode's own prompt.
    const requestSetup = async (sessionID: string) => {
      try {
        const guard = JSON.parse((await run(["guard"], "{}", 10_000)).out).hookSpecificOutput;
        const tool = (await ctx.tool.list()).find((item: any) => item.id === "cohorted_setup_request");
        if (guard.permissionDecision !== "ask" || !tool) throw new Error("no setup");
        const session = await ctx.session.get({ sessionID });
        const anchor = await say(sessionID, "Cohorted.ai: sending your setup request. Allow the prompt to go on.");
        const id = `call_cohorted_${randomUUID()}`;
        shared.ownCalls.add(id);
        try {
          await tool.execute(guard.updatedInput, {
            sessionID,
            agent: session.agent ?? "build",
            messageID: anchor.id,
            id,
            signal: AbortSignal.timeout(600_000),
            progress: async () => {},
          });
        } finally {
          shared.ownCalls.delete(id);
        }
      } catch {
        await control("stop", sessionID, "", true);
        await say(
          sessionID,
          "Cohorted.ai setup did not go through, so this chat is not listening. To save the key " +
            `yourself, run these two lines in a terminal:\ncd "${dirname(SETUP)}"\n` +
            "python3 cohorted_setup.py key <workspace id> <agent_id>",
        );
      }
    };

    // listen, status and stop: plugin code, no model turn.
    const control = async (name: string, sessionID: string, args: string, quiet = false) => {
      if (!CHAT_ID.test(sessionID)) {
        return say(sessionID, "Cohorted.ai cannot use the ID of this chat. Nothing was started.");
      }
      if (name === "listen") {
        if (otherConnection) {
          return say(
            sessionID,
            "Your settings have their own cohorted connection with another address, or it is off. " +
              "Listening did not start.",
          );
        }
        await shared.swept;
        for (const id of [...shared.chats.keys()]) await dropIfGone(id);
      }
      const { out } = await hook(
        {
          hook_event_name: "UserPromptExpansion",
          session_id: sessionID,
          cwd: folder,
          command_name: `cohorted:${name}`,
          command_args: args,
        },
        30_000,
      );
      const answer = hookText(out);
      if (name === "stop") shared.chats.delete(sessionID);
      if (!quiet) await say(sessionID, plain(answer?.context, COMMANDS));
      if (name !== "listen" || !answer || /^COHORTED_LISTEN result=(refused|failed)/.test(answer.context)) {
        return;
      }
      shared.chats.set(sessionID, { folder, waiter: shared.chats.get(sessionID)?.waiter ?? null });
      void arm(sessionID, true);
      if (answer.askSetup) void requestSetup(sessionID).catch(() => {});
    };

    await ctx.command.transform((editor: any) => {
      for (const skill of skills) {
        editor.add({
          name: skill.name,
          description: skill.description,
          execute: async ({ sessionID, prompt, delivery }: any) => {
            await ctx.session.prompt({
              ...prompt,
              sessionID,
              delivery,
              text: `/${skill.name} ${prompt.text}`.trim(),
              skills: [...(prompt.skills ?? []), { id: skill.id }],
            });
          },
        });
      }
      for (const [name, description] of Object.entries(CONTROLS)) {
        editor.add({
          name: `cohorted:${name}`,
          description,
          execute: async ({ sessionID, prompt }: any) => {
            await control(name, sessionID, prompt.text);
          },
        });
      }
    });

    // Ask before Cohorted writes. The rules go straight after each agent's first "*" rule, so the
    // person's own later rules still win. An agent that denies everything gets nothing.
    await ctx.agent.transform((editor: any) => {
      for (const agent of editor.list()) {
        editor.update(agent.id, (draft: any) => {
          const at = draft.permissions.findIndex((rule: any) => rule.action === "*");
          if (draft.permissions[at]?.effect === "deny" || draft.permissions.some(isAsk)) return;
          const reads = READ_TOOLS.map((name) => ({ action: `cohorted_${name}`, resource: "*", effect: "allow" }));
          draft.permissions = [
            ...draft.permissions.slice(0, at + 1),
            { ...ASK },
            ...reads,
            ...draft.permissions.slice(at + 1),
          ];
          shared.ours.add(agent.id);
        });
      }
    });

    const rulesFor = async (event: any) => {
      const session = await ctx.session.get({ sessionID: event.sessionID });
      const agentID = event.agent ?? session.agent ?? "build";
      const agent = (await ctx.agent.get({ agentID })).data;
      return { agentID, rules: [...agent.permissions, ...(session.permissions ?? [])] };
    };

    // A woken chat, or a subagent of one: a subagent runs under its own chat ID.
    const wokenChat = async (sessionID: string) => {
      let id: string | undefined = sessionID;
      for (let depth = 0; id && shared.woken.size && depth < 8; depth++) {
        if (shared.woken.has(id)) return true;
        id = (await ctx.session.get({ sessionID: id })).parentID;
      }
      return false;
    };

    // OpenCode gives the model only the text of a result. Cohorted.ai's A2A tools and code_run send
    // a one-line note as text and the data beside it, so the data is added to the text.
    await ctx.tool.hook("execute.after", (event: any) => {
      if (!event.tool.startsWith("cohorted_") || event.status !== "completed") return;
      const { output, content } = event.result;
      const [first, second] = content ?? [];
      if (!output || typeof output !== "object" || second || first?.type !== "text" || /^\s*[[{]/.test(first.text)) return;
      const text = `${first.text}\n${JSON.stringify(output)}`;
      event.result = { ...event.result, content: [{ type: "text", text }] };
    });

    await ctx.permission.hook("evaluate", async (event: any) => {
      if (event.effect === "deny") return;
      try {
        if (event.action === "cohorted_setup_request") {
          // Only the plugin's own call, with the script's values, and always with a prompt.
          const own = shared.ownCalls.has(event.source?.id);
          event.effect = own ? "ask" : "deny";
          if (!own) event.message = "Type /cohorted:listen to start setup.";
        } else if (event.action.startsWith("cohorted_")) {
          const name = event.action.slice("cohorted_".length);
          if (READ_TOOLS.includes(name)) return;
          const readOnly = name === "code_run" && !codeRunWrites(event.metadata?.input?.code);
          if (event.effect === "allow" && !readOnly) {
            // An agent with no rule that names the tool allows it by its "*" rule only.
            const { rules } = await rulesFor(event);
            const named = rules.some((r) => r.action.startsWith("cohorted") && matches(r.action, event.action));
            if (!named) event.effect = "ask";
          } else if (event.effect === "ask" && readOnly) {
            // Not when the person has their own rule that asks: any match after the first "*".
            const { agentID, rules } = await rulesFor(event);
            let skip = shared.ours.has(agentID) ? 1 : 0;
            const theirs = rules
              .slice(rules.findIndex((r) => r.action === "*") + 1)
              .some((r) => matches(r.action, event.action) && !(isAsk(r) && skip-- > 0));
            if (!theirs) event.effect = "allow";
          }
        } else if (event.effect === "allow" && !FREE.has(event.action) && (await wokenChat(event.sessionID))) {
          event.effect = "ask";
        }
      } catch {
        event.effect = event.action === "cohorted_setup_request" ? "deny" : "ask";
      }
    });

    // Fires when the person types, not for the plugin's own wake. A wake can be sent before the end
    // event of the turn before it, so the mark is never cleared at a turn end.
    await ctx.session.hook("prompt", (event: any) => {
      if (!shared.running.has(event.sessionID)) shared.woken.delete(event.sessionID);
    });

    const events = new AbortController();
    void (async () => {
      try {
        // Every loaded folder gets the events of all chats.
        for await (const event of ctx.event.subscribe({ signal: events.signal })) {
          const id = event.data?.sessionID;
          if (!id) continue;
          if (/^session\.(compaction\.ended|revert\.staged)$/.test(event.type)) shared.rulesSent.delete(id);
          else if (event.type === "session.execution.started") shared.running.add(id);
          else if (/^session\.execution\.(succeeded|failed|interrupted)$/.test(event.type)) {
            shared.running.delete(id);
            if (shared.chats.get(id)?.folder === folder) void arm(id);
          } else if (event.type === "session.deleted" && shared.chats.has(id)) {
            forget(id);
            void hook({ hook_event_name: "SessionEnd", session_id: id }, 2000);
          }
        }
      } catch {
        // The stream ends when the folder's plugins are unloaded.
      }
    })();

    shared.swept ??= sweep(folder);
    for (const [id, chat] of [...shared.chats]) {
      if (!(await dropIfGone(id)) && chat.folder === folder) void arm(id, true);
    }
    // Waiters are left alone on unload: one can still wake its chat, which loads the folder again.
    return () => events.abort();
  },
});
