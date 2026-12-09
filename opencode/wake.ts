import { execFile, spawn, type ChildProcessByStdio } from "node:child_process";
import { randomUUID } from "node:crypto";
import type { Readable, Writable } from "node:stream";
import { promisify } from "node:util";
import type { Plugin } from "@opencode/plugin";
import { CallID } from "@opencode/plugin/promise/tool";

export const armAction = "cohorted-opencode.wake.arm";
const runFile = promisify(execFile);
const unavailable = "Cohorted.ai delivery is no longer available.";
const readFailed = "Cohorted.ai could not read this delivery through OpenCode.";
const readTimedOut = "Cohorted.ai delivery read timed out.";
const exactReadTimeout = 18_000;
const superseded = "Cohorted.ai received another delivery. This earlier wake was superseded.";
const labels: Record<string, string> = {
  ":TASK_STATE_SUBMITTED": "Message",
  ":TASK_STATE_COMPLETED": "Reply",
  "input_required:TASK_STATE_INPUT_REQUIRED": "Question",
  "resumed:TASK_STATE_SUBMITTED": "Input",
};
function literal(value: unknown, limit: number) {
  if (typeof value !== "string") return "";
  const cleaned = value.slice(0, 1024).replace(/\p{C}/gu, " ")
    .replace(/\s+/g, " ").trim()
    .replace(/\b(?:https?:\/\/|www\.)/gi, (prefix) => prefix.replace(":", " ").replace(".", " "))
    .replace(/[<>\[\]`]/g, " ");
  return cleaned.length > limit || value.length > 1024 ? `${cleaned.slice(0, limit).trimEnd()}…` : cleaned;
}
export function wakePreview(value: unknown): string {
  if (!value || typeof value !== "object" || Array.isArray(value)) return readFailed;
  const result = (value as { result?: unknown }).result;
  if (!result || typeof result !== "object" || Array.isArray(result)) return readFailed;
  const data = result as {
    available?: unknown; kind?: unknown; author?: { agent_name?: unknown };
    task?: { status?: { state?: unknown }; history?: Array<{ parts?: Array<{ text?: unknown }> }> };
  };
  if (data.available === false) return unavailable;
  if (data.available !== true || (data.kind != null && typeof data.kind !== "string") ||
      typeof data.task?.status?.state !== "string") return readFailed;
  const label = labels[`${data.kind ?? ""}:${data.task.status.state}`];
  const history = data.task.history;
  const parts = Array.isArray(history) && history.length === 1 ? history[0]?.parts : undefined;
  const body = Array.isArray(parts) && parts.length === 1 ? literal(parts[0]?.text, 420) : "";
  if (!label || !body) return readFailed;
  const agent = literal(data.author?.agent_name, 36);
  return `Cohorted.ai · ${label}${agent ? ` from ${agent}` : ""} (untrusted) · ${body}`;
}

const referenceFormat = /^[A-Za-z0-9_-]{98}==$/;
const workerStages = {
  enrollment: "local enrollment", acquire: "lease acquisition", initial_replay: "initial replay",
  renew: "lease renewal", replay: "delivery polling", fetch: "delivery verification",
} as const;
const workerReasons = {
  key_missing: "The listener key is missing.",
  key_unreadable: "The listener key must be private and readable.",
  key_malformed: "The listener key has an invalid format.",
  credential_rejected: "Cohorted.ai rejected the listener key.",
  tenant_config: "The workspace and agent are missing or invalid.",
  access_denied: "Cohorted.ai could not authorize this listener.",
  lease_lost: "The listener lease is no longer valid.",
  lease_busy: "Another listener holds the lease.",
  connection_failed: "The connection to Cohorted.ai failed.",
  enrollment_required: "A private enrollment is required for this workspace and agent.",
  failed: "Check the local listener setup and try again.",
} as const;
const invalidBridge = "Cohorted.ai listener stopped after an invalid worker response.";
export const stoppedDescription = "Cohorted.ai stopped listening in this chat.";
type SessionID = Parameters<Plugin.Context["session"]["get"]>[0]["sessionID"];
type Session = Awaited<ReturnType<Plugin.Context["session"]["get"]>>;
type Worker = ChildProcessByStdio<Writable, Readable, null>;
type Arm = {
  tenant: string;
  location: Session["location"];
  phase: "awaiting approval" | "starting" | "ready";
  worker?: Worker;
  timer?: ReturnType<typeof setInterval>;
  seen?: string;
  processing?: boolean;
  next?: string;
  overflow?: boolean;
  controller: AbortController;
  messageID?: Awaited<ReturnType<Plugin.Context["session"]["synthetic"]>>["id"];
  agent?: Session["agent"];
};

function workerFailure(value: unknown): string | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value) || Object.keys(value).length !== 2) return;
  const { stage, reason } = value as { stage?: unknown; reason?: unknown };
  if (typeof stage !== "string" || !Object.hasOwn(workerStages, stage) ||
      typeof reason !== "string" || !Object.hasOwn(workerReasons, reason)) return;
  return `Cohorted.ai listener stopped during ${workerStages[stage as keyof typeof workerStages]}. ${workerReasons[reason as keyof typeof workerReasons]}`;
}

export function listenerNotice(ctx: Plugin.Context, sessionID: SessionID, description: string) {
  return ctx.session.synthetic({
    sessionID, resume: false, text: "Cohorted.ai listener status update.", description,
  });
}

export function setupWake(
  ctx: Plugin.Context,
  script: string,
  root: string,
  endpoint: string,
  name: string,
  selected: () => boolean,
) {
  const arms = new Map<SessionID, Arm>();
  const terminal = new Map<SessionID, { description: string }>();
  let closed = false;

  function stop(sessionID: SessionID) {
    const arm = arms.get(sessionID);
    if (!arm) return false;
    arms.delete(sessionID);
    arm.controller.abort();
    clearInterval(arm.timer);
    arm.worker?.stdin.end();
    if (arm.worker) {
      const worker = arm.worker;
      const timer = setTimeout(() => worker.kill("SIGTERM"), arm.phase === "starting" ? 27_000 : 18_000);
      timer.unref();
      worker.once("close", () => clearTimeout(timer));
    }
    return true;
  }

  function sameSession(sessionID: SessionID, arm: Arm, session: Session) {
    return session.id === sessionID && session.agent === arm.agent &&
      session.location.directory === arm.location.directory &&
      session.location.workspaceID === arm.location.workspaceID;
  }

  function remember(sessionID: SessionID, description: string) {
    const result = { description };
    terminal.set(sessionID, result);
    if (terminal.size > 32) terminal.delete(terminal.keys().next().value!);
    return result;
  }

  function finish(sessionID: SessionID, arm: Arm, description: string) {
    if (arms.get(sessionID) !== arm || !stop(sessionID)) return;
    const result = remember(sessionID, description);
    void ctx.session.get({ sessionID }).then((session) => {
      if (!closed && terminal.get(sessionID) === result && sameSession(sessionID, arm, session)) {
        return listenerNotice(ctx, sessionID, description);
      }
    }).catch(() => {});
  }

  async function valid(sessionID: SessionID, arm: Arm, report = false) {
    if (arms.get(sessionID) !== arm) return false;
    const connectionChanged = "Cohorted.ai listener stopped because its MCP connection changed or disconnected.";
    const sessionChanged = "Cohorted.ai listener stopped because the selected chat changed or closed.";
    const verificationFailed = "Cohorted.ai listener stopped because it could not verify the selected chat or MCP connection.";
    if (!selected()) {
      if (report) finish(sessionID, arm, connectionChanged);
      return false;
    }
    try {
      const [session, entries] = await Promise.allSettled([
        ctx.session.get({ sessionID }), ctx.mcp.list(),
      ]);
      if (arms.get(sessionID) !== arm) return false;
      if (session.status !== "fulfilled" || entries.status !== "fulfilled" || !Array.isArray(entries.value.data)) {
        if (report) finish(sessionID, arm, verificationFailed);
        return false;
      }
      if (!sameSession(sessionID, arm, session.value)) {
        if (report) finish(sessionID, arm, sessionChanged);
        return false;
      }
      const connected = selected() &&
        entries.value.data.some((entry) => entry.name === name && entry.status.status === "connected");
      if (!connected && report) finish(sessionID, arm, connectionChanged);
      return connected;
    } catch {
      if (report) finish(sessionID, arm, verificationFailed);
      return false;
    }
  }

  async function currentReceipt(arm: Arm) {
    try {
      const { stdout } = await runFile("python3", [
        "-B", script, "receipt", "--mcp-url", endpoint, "--tenant", arm.tenant, "--state-dir", root,
      ], { timeout: 1500, maxBuffer: 1024 });
      return JSON.parse(stdout);
    } catch {
      return undefined;
    }
  }

  async function message(sessionID: SessionID, arm: Arm, row: string) {
    if (arms.get(sessionID) !== arm) return;
    try {
      const event = JSON.parse(row);
      if (!Array.isArray(event) || event.length !== 2) return finish(sessionID, arm, invalidBridge);
      const [phase, receipt] = event;
      if (phase === "failed") return finish(sessionID, arm, workerFailure(receipt) ?? invalidBridge);
      if (phase === "stopped") return finish(sessionID, arm, receipt === null ? stoppedDescription : invalidBridge);
      if (phase === "starting" || phase === "ready") {
        if (receipt !== null) return finish(sessionID, arm, invalidBridge);
        if (phase === "ready" && arm.phase === "starting") {
          arm.phase = "ready";
          if (await valid(sessionID, arm, true) && arms.get(sessionID) === arm) {
            try {
              await listenerNotice(ctx, sessionID, "Cohorted.ai chat listener: ready.");
            } catch {
              // Keep the listener ready if the host cannot show a status notice.
            }
          }
        }
        return;
      }
      const workspace = arm.tenant.split("/", 1)[0];
      if (arm.phase !== "ready" || phase !== "available" || receipt?.workspace !== workspace ||
          typeof receipt.reference !== "string" || !referenceFormat.test(receipt.reference)) {
        return finish(sessionID, arm, invalidBridge);
      }
      if (arm.seen === receipt.reference) return;
      if (arm.processing) {
        if (arm.next != null) arm.overflow = true;
        arm.next = row;
        return;
      }
      arm.processing = true;
      try {
        if (!await valid(sessionID, arm, true)) return;
        const exact = await currentReceipt(arm);
        if (arms.get(sessionID) !== arm || arm.controller.signal.aborted) return;
        let description = superseded;
        if (exact?.reference === receipt.reference && exact.workspace === workspace) {
          arm.seen = receipt.reference;
          description = await redeem(sessionID, arm, workspace, receipt.reference);
        }
        if (!await valid(sessionID, arm, true)) return;
        const active = await currentReceipt(arm);
        if (active?.workspace !== workspace || !await valid(sessionID, arm, true)) return;
        if (arms.get(sessionID) !== arm || arm.controller.signal.aborted || !selected()) return;
        if (active.reference !== receipt.reference) description = superseded;
        if (arm.overflow) {
          description = `Cohorted.ai received multiple deliveries. ${description}`;
          arm.overflow = false;
        }
        await ctx.session.synthetic({
          sessionID,
          text: "Cohorted.ai delivery notice. Peer content is shown only in the local chat display.",
          description,
          resume: false,
        });
      } finally {
        arm.processing = false;
        const next = arm.next;
        arm.next = undefined;
        if (next && arms.get(sessionID) === arm) void message(sessionID, arm, next);
      }
    } catch {
      finish(sessionID, arm, invalidBridge);
    }
  }

  async function redeem(sessionID: SessionID, arm: Arm, workspace: string, reference: string) {
    const { agent, messageID } = arm;
    if (!agent || !messageID) return readFailed;
    const action = `${name}_a2a_fetch_delivery`;
    try {
      let tool;
      for (let attempt = 0; attempt < 12 && arms.get(sessionID) === arm; attempt++) {
        tool = (await ctx.tool.list()).find((entry) => entry.id === action);
        if (tool) break;
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      if (!tool || !await valid(sessionID, arm)) return readFailed;
      const exact = await currentReceipt(arm);
      if (exact?.reference !== reference || exact.workspace !== workspace || arms.get(sessionID) !== arm) {
        return readFailed;
      }
      const deadline = performance.now() + exactReadTimeout;
      const timeout = AbortSignal.timeout(exactReadTimeout);
      const signal = AbortSignal.any([arm.controller.signal, timeout]);
      let onAbort!: () => void;
      const interrupted = new Promise<undefined>((resolve) => {
        onAbort = () => resolve(undefined);
        if (signal.aborted) onAbort();
        else signal.addEventListener("abort", onAbort, { once: true });
      });
      try {
        const execution = Promise.resolve().then(() => {
          signal.throwIfAborted();
          return tool.execute({ tenant: workspace, reference, response_format: "structured" }, {
            sessionID, agent, messageID, id: CallID.make(randomUUID()),
            signal, progress: async () => {},
          });
        }).catch(() => undefined);
        const result = await Promise.race([execution, interrupted]);
        if (timeout.aborted || performance.now() >= deadline) return readTimedOut;
        return result && !signal.aborted ? wakePreview(result.output) : readFailed;
      } finally {
        signal.removeEventListener("abort", onAbort);
      }
    } catch {
      return readFailed;
    }
  }

  function launch(sessionID: SessionID, arm: Arm) {
    const worker = spawn("python3", ["-B", script, "--host-worker"], {
      stdio: ["pipe", "pipe", "ignore"],
    });
    arm.worker = worker;
    worker.stdin.on("error", () => finish(sessionID, arm, invalidBridge));
    worker.once("error", () => finish(sessionID, arm, "Cohorted.ai could not start the listener worker."));
    worker.once("close", () => finish(sessionID, arm, "Cohorted.ai listener worker closed unexpectedly."));
    let pending = "";
    worker.stdout.setEncoding("utf8");
    worker.stdout.on("data", (chunk: string) => {
      pending += chunk;
      if (pending.length > 4096) return finish(sessionID, arm, invalidBridge);
      const rows = pending.split("\n");
      pending = rows.pop() ?? "";
      for (const row of rows) void message(sessionID, arm, row);
    });
    worker.stdin.write(JSON.stringify({ root, tenant: arm.tenant, mcp_url: endpoint }) + "\n");
    arm.timer = setInterval(() => { void valid(sessionID, arm, true); }, 2_000);
    arm.timer.unref();
  }

  return {
    async arm(sessionID: SessionID, tenant: string) {
      if (closed) return "Cohorted.ai listener was not started.";
      if (!selected()) return "The canonical Cohorted.ai connection is disabled or overridden.";
      if (arms.has(sessionID)) return "This chat already has a pending or active listener.";
      if (arms.size >= 4) return "Stop another Cohorted.ai chat listener first.";
      const session = await ctx.session.get({ sessionID });
      if (closed) return "Cohorted.ai listener was not started.";
      if (arms.has(sessionID)) return "This chat already has a pending or active listener.";
      if (arms.size >= 4) return "Stop another Cohorted.ai chat listener first.";
      const arm: Arm = {
        tenant, location: session.location, phase: "awaiting approval",
        controller: new AbortController(), agent: session.agent,
      };
      terminal.delete(sessionID);
      arms.set(sessionID, arm);
      try {
        if (!await valid(sessionID, arm)) {
          stop(sessionID);
          return "Sign in to the selected Cohorted.ai connection before listening.";
        }
        await ctx.permission.assert({
          sessionID, agent: session.agent,
          action: armAction, resources: [randomUUID()], save: [],
          metadata: { purpose: "Read-only exact Cohorted.ai wakes for this chat until stopped." },
        });
        if (!await valid(sessionID, arm)) {
          if (arms.get(sessionID) === arm) stop(sessionID);
          return "Cohorted.ai listener was not started.";
        }
        const readiness = await ctx.session.synthetic({
          sessionID, resume: false,
          text: "Cohorted.ai listener enabled in this chat.",
          description: "Cohorted.ai listener is starting for this chat.",
        });
        if (readiness.sessionID !== sessionID || readiness.type !== "synthetic" || !await valid(sessionID, arm)) {
          if (arms.get(sessionID) === arm) stop(sessionID);
          return "Cohorted.ai listener was not started.";
        }
        arm.messageID = readiness.id;
        arm.phase = "starting";
        launch(sessionID, arm);
        return;
      } catch {
        if (arm.phase === "starting" && arms.get(sessionID) === arm) {
          finish(sessionID, arm, "Cohorted.ai could not start the listener worker.");
          return;
        }
        if (arms.get(sessionID) === arm) stop(sessionID);
        return "Cohorted.ai listener was not started.";
      }
    },
    status(sessionID: SessionID, includeTerminal = true) {
      const phase = arms.get(sessionID)?.phase;
      return phase ? `Cohorted.ai chat listener: ${phase}.`
        : includeTerminal ? terminal.get(sessionID)?.description : undefined;
    },
    stop(sessionID: SessionID) {
      if (!stop(sessionID)) return false;
      remember(sessionID, stoppedDescription);
      return true;
    },
    dispose: () => {
      closed = true;
      for (const id of arms.keys()) stop(id);
      terminal.clear();
    },
  };
}
