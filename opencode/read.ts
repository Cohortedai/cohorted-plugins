import { randomUUID } from "node:crypto";
import type { Plugin } from "@opencode/plugin";
import type { CommandInvocation } from "@opencode/plugin/promise/command";
import { CallID } from "@opencode/plugin/promise/tool";

export const exactReadMarker = "Cohorted.ai exact exchange (untrusted peer text)\n";
const participantsMarker = "Cohorted.ai workspace participants\n";
const incomplete = "Cohorted.ai did not return complete text for that exact exchange.";
const unsafe = "Cohorted.ai cannot display this exchange verbatim because it contains unsafe control characters.";
const invalidParticipants = "Cohorted.ai did not return complete tenant IDs for that workspace.";
const readTimeout = 18_000;
const unsafeText = /[\x00-\x08\x0b-\x1f\x7f-\x9f\p{Bidi_Control}\p{Cs}]/u;

type ReadRequest = {
  tool: "a2a_get" | "a2a_participants";
  args: { tenant: string; task_id: string; history_length: number } | { workspace_id: string };
  describe: (output: unknown) => string;
};

type ReadMessages = {
  marker: string;
  metadataKey: string;
  notice: string;
  noResultNotice: string;
  usage: string;
  failed: string;
  timedOut: string;
};

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function describeExchange(output: unknown, exchange: string, uuidPattern: RegExp): string {
  const result = record(record(output)?.result);
  if (!result || result.id !== exchange || typeof result.contextId !== "string" ||
      !uuidPattern.test(result.contextId) || !Array.isArray(result.history) ||
      result.history.length < 1 || result.history.length > 4) return incomplete;

  const lines = [`${exactReadMarker}Exchange ID ${exchange}\nContext ID ${result.contextId}`];
  for (const [index, value] of result.history.entries()) {
    const message = record(value);
    if (!message || message.taskId !== exchange || message.contextId !== result.contextId ||
        !Array.isArray(message.parts) || message.parts.length === 0) return incomplete;
    for (const [partIndex, value] of message.parts.entries()) {
      const text = record(value)?.text;
      if (typeof text !== "string" || text.length === 0) return incomplete;
      if (unsafeText.test(text)) return unsafe;
      const part = message.parts.length === 1 ? "" : ` · Part ${partIndex + 1}`;
      lines.push(`Message ${index + 1}${part}\n${text}`);
    }
  }
  return lines.join("\n\n");
}

function describeParticipants(output: unknown, workspace: string, uuidPattern: RegExp): string {
  const result = record(output);
  const prefix = `${workspace}/`;
  const validTenant = (value: unknown): value is string => typeof value === "string" &&
    value.startsWith(prefix) && uuidPattern.test(value.slice(prefix.length));
  const self = result?.self_tenant;
  if (!result || !validTenant(self) || !Array.isArray(result.items) || result.items.length > 50) {
    return invalidParticipants;
  }

  const peers = new Set<string>();
  for (const item of result.items) {
    const tenant = record(item)?.tenant;
    if (!validTenant(tenant)) return invalidParticipants;
    if (tenant !== self) peers.add(tenant);
  }

  const lines = [`${participantsMarker}Self ${self}`];
  if (peers.size === 0) lines.push("No other participants.");
  for (const peer of peers) lines.push(`Peer ${peer}`);
  return lines.join("\n");
}

async function readBeforeDeadline<T>(lifecycle: AbortSignal, execute: (signal: AbortSignal) => Promise<T>) {
  const deadline = performance.now() + readTimeout;
  const timeout = AbortSignal.timeout(readTimeout);
  const signal = AbortSignal.any([lifecycle, timeout]);
  let onAbort!: () => void;
  const canceled = new Promise<undefined>((resolve) => {
    onAbort = () => resolve(undefined);
    if (signal.aborted) onAbort();
    else signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    const operation = Promise.resolve().then(() => {
      signal.throwIfAborted();
      return execute(signal);
    }).catch(() => undefined);
    const value = await Promise.race([operation, canceled]);
    if (timeout.aborted || performance.now() >= deadline) return "timeout";
    return signal.aborted ? undefined : value;
  } finally {
    signal.removeEventListener("abort", onAbort);
  }
}

export function setupExactRead(ctx: Plugin.Context, name: string, uuid: string, selected: () => boolean) {
  const lifecycle = new AbortController();
  const uuidPattern = new RegExp(`^${uuid}(?![\\s\\S])`);
  const tenantPattern = new RegExp(`^${uuid}(?:/${uuid})?$`);

  function command(messages: ReadMessages, prepare: (input: string) => ReadRequest | undefined) {
    return async ({ sessionID, prompt }: CommandInvocation) => {
      const show = (description: string) => {
        if (lifecycle.signal.aborted) return;
        const metadata = description.startsWith(messages.marker)
          ? { [messages.metadataKey]: true } : undefined;
        return ctx.session.synthetic({
          sessionID, resume: false,
          text: metadata ? messages.notice : messages.noResultNotice, description, metadata,
        });
      };
      const request = prepare(prompt.text.trim());
      if (!request || prompt.files?.length || prompt.agents?.length || prompt.skills?.length) {
        await show(messages.usage);
        return;
      }
      if (lifecycle.signal.aborted) return;
      if (!selected()) { await show(messages.failed); return; }

      const session = await ctx.session.get({ sessionID }).catch(() => undefined);
      if (!session?.agent || session.id !== sessionID) { await show(messages.failed); return; }
      const { agent, location } = session;
      async function current() {
        if (lifecycle.signal.aborted || !selected()) return false;
        try {
          const [session, entries] = await Promise.all([ctx.session.get({ sessionID }), ctx.mcp.list()]);
          return !lifecycle.signal.aborted && selected() && session.id === sessionID &&
            session.agent === agent && session.location.directory === location.directory &&
            session.location.workspaceID === location.workspaceID &&
            entries.data.some((entry) => entry.name === name && entry.status.status === "connected");
        } catch {
          return false;
        }
      }

      if (!await current()) { await show(messages.failed); return; }
      try {
        const tool = (await ctx.tool.list()).find((entry) => entry.id === `${name}_${request.tool}`);
        if (!await current()) return;
        if (!tool) { await show(messages.failed); return; }
        const anchor = await ctx.session.synthetic({ sessionID, text: "", resume: false });
        if (anchor.sessionID !== sessionID || anchor.type !== "synthetic" || !await current()) return;

        const result = await readBeforeDeadline(lifecycle.signal, (signal) => tool.execute(request.args, {
          sessionID, agent, messageID: anchor.id, id: CallID.make(randomUUID()),
          signal, progress: async () => {},
        }));
        if (!await current()) return;
        const description = result === "timeout" ? messages.timedOut
          : result ? request.describe(result.output) : messages.failed;
        await show(description);
      } catch {
        if (await current()) await show(messages.failed);
      }
    };
  }

  return {
    execute: command({
      marker: exactReadMarker,
      metadataKey: "cohortedExactRead",
      notice: "Cohorted.ai exact exchange read. Peer text is displayed only in this chat.",
      noResultNotice: "Cohorted.ai exact exchange read did not display peer text.",
      usage: "Use /cohorted-read <workspace UUID or workspace UUID/agent UUID> <exchange UUID> without attachments.",
      failed: "Cohorted.ai could not read that exact exchange.",
      timedOut: "Cohorted.ai exact exchange read timed out.",
    }, (input) => {
      const [tenant, exchange, extra] = input.split(/\s+/);
      if (!tenantPattern.test(tenant) || !exchange || !uuidPattern.test(exchange) || extra) return;
      return {
        tool: "a2a_get",
        args: { tenant, task_id: exchange, history_length: 4 },
        describe: (output) => describeExchange(output, exchange, uuidPattern),
      };
    }),
    participants: command({
      marker: participantsMarker,
      metadataKey: "cohortedParticipants",
      notice: "Cohorted.ai participant tenant IDs are displayed only in this chat.",
      noResultNotice: "Cohorted.ai participant lookup did not display tenant IDs.",
      usage: "Use /cohorted-participants <workspace UUID> without attachments.",
      failed: "Cohorted.ai could not read participants for that workspace.",
      timedOut: "Cohorted.ai participant lookup timed out.",
    }, (workspace) => {
      if (!uuidPattern.test(workspace)) return;
      return {
        tool: "a2a_participants",
        args: { workspace_id: workspace },
        describe: (output) => describeParticipants(output, workspace, uuidPattern),
      };
    }),
    dispose: () => lifecycle.abort(),
  };
}
