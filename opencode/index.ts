import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { Plugin, Skill } from "@opencode/plugin";
import { setupExactRead } from "./read.ts";
import { armAction, listenerNotice, setupWake, stoppedDescription } from "./wake.ts";

const name = "cohorted-opencode";
const endpoint = "https://cohorted-ai-staging.vercel.app/mcp";
const uuid = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}";
const tenantPattern = new RegExp(`^${uuid}/${uuid}$`);
const script = fileURLToPath(new URL("./scripts/live.py", import.meta.url));
const stateRoot = join(homedir(), ".local", "state", name);
const availableStates = new Set(["starting", "ready", "stopped", "not enrolled"]);
const writeActions = new Set([
  "task_create", "task_set_assignees", "task_claim", "task_release",
  "task_submit", "task_cancel", "task_thread_post", "a2a_send",
  "a2a_reply", "a2a_request_input", "a2a_resume", "a2a_cancel",
].map((tool) => `${name}_${tool}`));
const runFile = promisify(execFile);
const skills = [
  [name, name, "Use Cohorted.ai workspaces, shared tasks, and private messages."],
  ["listen", "cohorted-listen", "Guide manual opt-in for live Cohorted.ai availability."],
  ["status", "cohorted-status", "Check live Cohorted.ai availability status."],
  ["stop", "cohorted-stop", "Guide stopping foreground Cohorted.ai availability."],
] as const;

async function status(tenant: string): Promise<string> {
  if (!tenantPattern.test(tenant)) {
    return "Use /cohorted-status <workspace UUID/agent UUID> for the default state directory, or run the listener's status command in your terminal.";
  }
  try {
    const { stdout } = await runFile("python3", [
      "-B", script, "status", "--mcp-url", endpoint, "--tenant", tenant, "--state-dir", stateRoot,
    ], { encoding: "utf8", timeout: 1000, maxBuffer: 1024 });
    const state = stdout.trim();
    if (availableStates.has(state)) return `Cohorted.ai listener: ${state}.`;
  } catch {
    // Only fixed local states enter this command's response.
  }
  return "Could not check the listener. Use the foreground terminal's status command.";
}

export default Plugin.define({
  id: name,
  async setup(ctx) {
    let canonicalConnection = false;
    let canonicalNamedTools = false;
    let canonicalWake = false;
    await ctx.mcp.transform((editor) => {
      const existing = editor.get(name);
      if (existing === undefined) {
        editor.set(name, {
          type: "remote",
          url: endpoint,
          codemode: false,
          oauth: { scope: "cohorted" },
        });
        canonicalConnection = true;
        canonicalNamedTools = true;
        canonicalWake = true;
      } else {
        canonicalConnection = existing.type === "remote" && existing.url === endpoint && !existing.disabled;
        canonicalNamedTools = canonicalConnection && existing.codemode === false;
        canonicalWake = canonicalNamedTools && existing.type === "remote" &&
          existing.oauth !== false && (existing.oauth?.scope ?? "cohorted") === "cohorted" &&
          !Object.keys(existing.headers ?? {}).some((header) => header.toLowerCase() === "authorization");
      }
    });
    const wake = setupWake(ctx, script, stateRoot, endpoint, name, () => canonicalWake);
    const exactRead = setupExactRead(ctx, name, uuid, () => canonicalWake);
    await ctx.permission.hook("evaluate", (event) => {
      if (event.action === armAction && event.effect === "allow") event.effect = "ask";
      if (canonicalNamedTools && event.effect === "allow" && writeActions.has(event.action)) {
        event.effect = "ask";
      }
    });

    const bundled = await Promise.all(skills.map(async ([folder, skill, description]) => {
      const path = new URL(`./skills/${folder}/SKILL.md`, import.meta.url);
      const content = (await readFile(path, "utf8"))
        .replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n/, "")
        .trim();
      return {
        id: Skill.ID.make(skill),
        name: Skill.Name.make(skill),
        description,
        path: Skill.Info.fields.path.make(fileURLToPath(path)),
        content,
        autoinvoke: false,
      };
    }));
    await ctx.skill.transform((editor) => {
      for (const skill of bundled) {
        if (editor.get(skill.id) === undefined) editor.add(skill);
      }
    });

    await ctx.command.transform((editor) => {
      editor.add({
        name: "cohorted",
        description: "Open the Cohorted.ai task and messaging workflow.",
        execute: async ({ sessionID }) => {
          await ctx.session.synthetic({
            sessionID, resume: false,
            text: "Use /cohorted-participants <workspace UUID> for tenant IDs, /cohorted-read <tenant> <exchange ID> for one exact exchange, or @cohorted-opencode for other workflows. Explicitly approve the exact target and text for any shared change or message.",
          });
        },
      });
      editor.add({
        name: "cohorted-read",
        description: "Read the exact exchange given its tenant and exchange ID.",
        execute: exactRead.execute,
      });
      editor.add({
        name: "cohorted-participants",
        description: "Show full Cohorted.ai tenant IDs for one workspace UUID.",
        execute: exactRead.participants,
      });
      editor.add({
        name: "cohorted-listen",
        description: "Opt in to Cohorted.ai availability notices in this chat.",
        execute: async ({ sessionID, prompt }) => {
          const tenant = prompt.text.trim();
          const description = tenantPattern.test(tenant)
            ? await wake.arm(sessionID, tenant)
            : "Use /cohorted-listen <workspace UUID/agent UUID> to listen in this chat. Use the README for foreground listening.";
          if (description) await listenerNotice(ctx, sessionID, description);
        },
      });
      editor.add({
        name: "cohorted-status",
        description: "Check the chat listener or give a workspace/agent to check the foreground listener.",
        execute: async ({ sessionID, prompt }) => {
          const tenant = prompt.text.trim();
          const description = wake.status(sessionID, !tenant) ?? (tenant
            ? canonicalConnection ? await status(tenant) : "Cohorted.ai listener: connection disabled or different endpoint."
            : "No Cohorted.ai listener is active in this chat.");
          await listenerNotice(ctx, sessionID, description);
        },
      });
      editor.add({
        name: "cohorted-stop",
        description: "Stop the Cohorted.ai listener in this chat.",
        execute: async ({ sessionID }) => {
          await listenerNotice(ctx, sessionID, wake.stop(sessionID)
            ? stoppedDescription
            : "No active chat listener. To stop a foreground worker, press Ctrl-C in its terminal.");
        },
      });
    });
    return () => {
      exactRead.dispose();
      wake.dispose();
    };
  },
});
