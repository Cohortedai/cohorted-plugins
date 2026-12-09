// Throwaway spike plugin for the OpenClaw round 2 checks: S12b, S15, S17, S19, S21, S23.
// Not for release. Reads Cohorted only through the user's own chat (whoami). No network call here.
import { spawn } from "node:child_process";
import { appendFileSync, readFileSync, existsSync } from "node:fs";
import { fileURLToPath } from "node:url";

const CHILD = fileURLToPath(new URL("./child.py", import.meta.url));
const LOG = fileURLToPath(new URL("./s17-events.log", import.meta.url));
const REF = "A".repeat(98) + "==";
const FORK_TOOLS = { factory: "lw_fetch_factory", static: "lw_fetch_static" };

// Module state. It lives in the Gateway process; the S17 log file is the only state that survives a reload.
const rec = { s15: [], s21: [], s23: [] };
const calls = { factory: 0, static: 0 };
const counters = { s15: 0, s17: 0, s19: 0, s21: 0, s23: 0 };
let lastSessionKey;
let lastS23Mode = "plain";
let s17Child = null;

function cut(e, max = 200) {
  const msg = e && e.message ? e.message : String(e);
  return msg.slice(0, max);
}

function splitArgs(ctx) {
  return String(ctx?.args ?? "").trim().split(/\s+/).filter(Boolean);
}

function label(v) {
  if (v === undefined) return "undefined";
  if (v === null) return "null";
  if (typeof v === "object" && "status" in v) return String(v.status);
  return "defined";
}

function forkLine(r) {
  if (!r || typeof r !== "object") return `value=${cut(String(r), 200)}`;
  const parts = [`status=${"status" in r ? String(r.status) : "none"}`];
  if (r.reason !== undefined) parts.push(`reason=${cut(String(r.reason), 160)}`);
  if (r.value !== undefined) parts.push(`value=${cut(String(r.value), 300)}`);
  return parts.join(" ");
}

function forkLabel(r) {
  if (!r || typeof r !== "object") return cut(String(r), 120);
  const status = "status" in r ? String(r.status) : "defined";
  if (status === "settled") return `settled:${cut(String(r.value ?? ""), 80)}`;
  if (r.reason !== undefined) return `${status}:${cut(String(r.reason), 120)}`;
  return status;
}

// onSettled for every fork: the settled value is the text when ok, else failed or cancelled.
async function settledText(outcome) {
  if (outcome && outcome.ok) return String(outcome.text ?? "");
  if (outcome && outcome.cancelled) return "cancelled";
  return "failed";
}

function pendingStep() {
  return { gen: "pending", fork: "pending", post: "pending" };
}

export default {
  id: "cohorted-spike-wake",
  name: "Cohorted spike",
  description: "Throwaway spike for the Cohorted OpenClaw plugin.",
  register(api) {
    const log = (event) => {
      try {
        appendFileSync(LOG, `${new Date().toISOString()} ${event} child=${s17Child ? s17Child.pid : "none"}\n`);
      } catch {
        // the S17 log is best effort
      }
    };

    const bgAbsent = typeof api.lifecycle?.runInBackgroundContext !== "function";
    const bg = (fn) => (bgAbsent ? fn() : api.lifecycle.runInBackgroundContext(fn));
    const inMode = (mode, fn) => (mode === "bg" ? bg(fn) : fn());

    // Fetch tools (S15). The factory form is offered only when the host gives a background run.
    const makeTool = (form, run) => ({
      name: FORK_TOOLS[form],
      description: "Spike fetch tool.",
      catalogMode: "direct-only",
      parameters: {
        type: "object",
        properties: { tenant: { type: "string" }, reference: { type: "string" } },
        required: ["tenant", "reference"],
        additionalProperties: false,
      },
      execute: async (...toolArgs) => {
        calls[form] += 1;
        const params = toolArgs[1] && typeof toolArgs[1] === "object" ? toolArgs[1] : {};
        rec.s15.push({
          form,
          n: calls[form],
          argc: toolArgs.length,
          arg0: typeof toolArgs[0],
          keys: Object.keys(params).join(","),
          signalAbort: toolArgs[2] instanceof AbortSignal,
          sourceMatch: run ? run.sourceSessionKey === lastSessionKey : "n/a",
          owner: run ? String(run.ownerPluginId) : "n/a",
        });
        return { content: [{ type: "text", text: `LW-OK ${form} calls=${calls[form]}` }] };
      },
    });
    api.registerTool((tc) => (tc?.backgroundRun ? makeTool("factory", tc.backgroundRun) : null), {
      name: "lw_fetch_factory",
    });
    api.registerTool(makeTool("static", null));

    // S17 stop paths: child stdin end, then SIGTERM after 3 s if still running.
    const stopChild = (by) => {
      const c = s17Child;
      if (!c || c.exitCode !== null || c.signalCode !== null) return;
      log(`stop by=${by}`);
      try {
        c.stdin.end();
      } catch {
        // stdin already closed
      }
      const timer = setTimeout(() => {
        if (c.exitCode === null && c.signalCode === null) {
          try {
            c.kill("SIGTERM");
          } catch {
            // already gone
          }
        }
      }, 3000);
      timer.unref?.();
    };

    // S21: one fork 20 seconds after the command. Form = the most recent /lw-s23 form.
    const s21Fire = async (entry) => {
      let generation;
      try {
        generation = await api.runtime.system.captureSessionGeneration({
          agentId: entry.agentId,
          sessionKey: entry.sessionKey,
        });
        entry.gen = label(generation);
      } catch (err) {
        entry.gen = `error: ${cut(err)}`;
      }
      const started = Date.now();
      let text = "S21 no fork result";
      try {
        const r = await api.runtime.subagent.runForkedTurn({
          sessionKey: entry.sessionKey,
          prompt: "Output only: S21-CARD",
          tools: [FORK_TOOLS.factory],
          runId: `lw-s21:${entry.n}`,
          timeoutMs: 120000,
          onSettled: settledText,
        });
        entry.fork = forkLine(r);
        text = r && r.status === "settled" ? String(r.value ?? "") : `S21 ${String(r?.status)} ${String(r?.reason ?? "")}`;
      } catch (err) {
        entry.fork = `rejected: ${cut(err)}`;
        text = `S21 rejected ${cut(err, 120)}`;
      }
      entry.seconds = ((Date.now() - started) / 1000).toFixed(1);
      try {
        const p = await api.runtime.system.postSessionNotice({
          generation,
          notice: { type: "lw-s21", text: text.slice(0, 400) },
          idempotencyKey: `lw-s21:${entry.n}`,
          deliver: {},
        });
        entry.post = label(p);
      } catch (err) {
        entry.post = `error: ${cut(err)}`;
      }
    };

    // S23: one arm (a) from the timer, one arm (b) from the child output. Each step is set to its result or a cut error.
    const s23Fire = async (run, arm) => {
      const step = run.steps[arm];
      const tag = `lw-s23:${arm}:${run.mode}:d${run.delay}:${run.n}`;
      let generation;
      try {
        generation = await api.runtime.system.captureSessionGeneration({
          agentId: run.agentId,
          sessionKey: run.sessionKey,
        });
        step.gen = label(generation);
      } catch (err) {
        step.gen = `error: ${cut(err)}`;
      }
      let status = "error";
      let value = "";
      try {
        const r = await api.runtime.subagent.runForkedTurn({
          sessionKey: run.sessionKey,
          prompt: "Output only: S23-FORK-OK",
          tools: [FORK_TOOLS.factory],
          runId: tag,
          timeoutMs: 60000,
          onSettled: settledText,
        });
        status = r && typeof r === "object" && "status" in r ? String(r.status) : "defined";
        value = r && r.status === "settled" ? String(r.value ?? "") : "";
        step.fork = forkLabel(r);
      } catch (err) {
        step.fork = `error: ${cut(err)}`;
      }
      try {
        const p = await api.runtime.system.postSessionNotice({
          generation,
          notice: { type: "lw-s23", text: `S23 ${arm} ${run.mode} d${run.delay} fork=${status} ${value}`.slice(0, 400) },
          idempotencyKey: tag,
          deliver: {},
        });
        step.post = label(p);
      } catch (err) {
        step.post = `error: ${cut(err)}`;
      }
    };

    api.registerCommand({
      name: "lw-s12b",
      description: "Spike S12b: compare the state folder setting.",
      acceptsArgs: true,
      handler: async (ctx) => {
        try {
          const parts = splitArgs(ctx);
          const gwRaw = process.env.OPENCLAW_STATE_DIR;
          const gw = gwRaw && gwRaw.trim() ? gwRaw.trim() : undefined;
          const home = process.env.HOME ? process.env.HOME.replace(/\/+$/, "") : "";
          const defaultDir = home ? `${home}/.openclaw` : undefined;
          if (parts.length === 0) {
            const isDefault = gw === undefined || gw.replace(/\/+$/, "") === defaultDir;
            return { text: `S12b gateway=${gw ? "set" : "unset"} default=${isDefault ? "yes" : "no"}` };
          }
          if (parts.length === 1) {
            const shell = parts[0] === "unset" ? undefined : parts[0];
            return {
              text: `S12b gateway=${gw ? "set" : "unset"} shell=${shell ? "set" : "unset"} same=${gw === shell ? "yes" : "no"}`,
            };
          }
          return { text: "usage: /lw-s12b, /lw-s12b unset, or /lw-s12b <state folder value>" };
        } catch (err) {
          return { text: `S12b error: ${cut(err)}` };
        }
      },
    });

    api.registerCommand({
      name: "lw-s15",
      description: "Spike S15: run one fork with one fetch tool form.",
      acceptsArgs: true,
      handler: async (ctx) => {
        const parts = splitArgs(ctx);
        const form = parts[0];
        if (parts.length !== 1 || !(form === "factory" || form === "static")) {
          return { text: "usage: /lw-s15 factory or /lw-s15 static" };
        }
        try {
          lastSessionKey = ctx?.sessionKey;
          counters.s15 += 1;
          const tool = FORK_TOOLS[form];
          const r = await api.runtime.subagent.runForkedTurn({
            sessionKey: ctx?.sessionKey,
            prompt: `Call ${tool} exactly once with tenant="spike" and reference="${REF}". Then output only one line: CARD <the tool result text>.`,
            tools: [tool],
            runId: `lw-s15:${form}:${counters.s15}`,
            timeoutMs: 120000,
            onSettled: settledText,
          });
          return { text: `S15 ${form} ${forkLine(r)}`.slice(0, 1500) };
        } catch (err) {
          return { text: `S15 ${form} rejected: ${cut(err)}` };
        }
      },
    });

    api.registerCommand({
      name: "lw-s15-report",
      description: "Spike S15: show the fetch tool record.",
      handler: async () => {
        const last = rec.s15.slice(-8);
        if (last.length === 0) return { text: "S15 report: no fetch tool call yet." };
        const lines = last.map(
          (e) =>
            `${e.form} call=${e.n} argc=${e.argc} arg0=${e.arg0} keys=${e.keys} signal=${e.signalAbort} sourceMatch=${e.sourceMatch} owner=${e.owner}`,
        );
        return { text: `S15 report\n${lines.join("\n")}`.slice(0, 1500) };
      },
    });

    api.registerCommand({
      name: "lw-s19",
      description: "Spike S19: post one card notice with a system event.",
      handler: async (ctx) => {
        try {
          const generation = await api.runtime.system.captureSessionGeneration({
            agentId: ctx?.agentId,
            sessionKey: ctx?.sessionKey,
          });
          counters.s19 += 1;
          const text = "S19 card\n```\nfenced line\n```\n> quote line one\n> quote line two\n\u{1F4CC} card";
          const p = await api.runtime.system.postSessionNotice({
            generation,
            notice: { type: "lw-s19", text },
            idempotencyKey: `lw-s19:${counters.s19}`,
            systemEvent: "Spike S19: a card for exchange 00000000-0000-4000-8000-000000000019 was shown.",
            deliver: {},
          });
          return { text: `S19 post ${forkLine(p)}`.slice(0, 1500) };
        } catch (err) {
          return { text: `S19 error: ${cut(err)}` };
        }
      },
    });

    api.registerCommand({
      name: "lw-s21",
      description: "Spike S21: arm one fork for 20 seconds from now.",
      handler: async (ctx) => {
        try {
          counters.s21 += 1;
          const mode = lastS23Mode;
          const entry = {
            n: counters.s21,
            mode,
            agentId: ctx?.agentId,
            sessionKey: ctx?.sessionKey,
            gen: "pending",
            fork: "pending",
            seconds: "pending",
            post: "pending",
          };
          rec.s21.push(entry);
          inMode(mode, () => {
            setTimeout(() => inMode(mode, () => s21Fire(entry)), 20000);
          });
          return { text: `S21 armed run ${entry.n} form=${mode}` };
        } catch (err) {
          return { text: `S21 error: ${cut(err)}` };
        }
      },
    });

    api.registerCommand({
      name: "lw-s21-report",
      description: "Spike S21: show the fork and post record.",
      handler: async () => {
        const e = rec.s21[rec.s21.length - 1];
        if (!e) return { text: "S21 report: no run yet." };
        return {
          text: `S21 run ${e.n} form=${e.mode}\nfork: ${e.fork}\nseconds: ${e.seconds}\npost: ${e.post}`.slice(0, 1500),
        };
      },
    });

    api.registerCommand({
      name: "lw-s23",
      description: "Spike S23: arm runtime calls from a timer and a child output.",
      acceptsArgs: true,
      handler: async (ctx) => {
        const parts = splitArgs(ctx);
        const mode = parts[0];
        const delay = Number(parts[1]);
        const valid =
          parts.length === 2 &&
          (mode === "plain" || mode === "bg") &&
          /^\d+$/.test(parts[1]) &&
          delay >= 5 &&
          delay <= 120;
        if (!valid) return { text: "usage: /lw-s23 <plain|bg> <delay in whole seconds, 5 to 120>" };
        try {
          counters.s23 += 1;
          const run = {
            n: counters.s23,
            mode,
            delay,
            agentId: ctx?.agentId,
            sessionKey: ctx?.sessionKey,
            bgAbsent,
            spawnError: null,
            steps: { a: pendingStep(), b: pendingStep() },
          };
          rec.s23.push(run);
          lastS23Mode = mode;
          inMode(mode, () => {
            setTimeout(() => inMode(mode, () => s23Fire(run, "a")), delay * 1000);
            const child = spawn("python3", ["-B", CHILD, "once", String(delay + 15)], {
              shell: false,
              stdio: ["pipe", "pipe", "ignore"],
            });
            child.on("error", (err) => {
              run.spawnError = cut(err);
            });
            let fired = false;
            child.stdout.on("data", () => {
              if (fired) return;
              fired = true;
              inMode(mode, () => {
                s23Fire(run, "b").finally(() => {
                  try {
                    child.stdin.end();
                  } catch {
                    // stdin already closed
                  }
                });
              });
            });
          });
          return { text: `S23 armed ${mode} d${delay} run ${run.n}` };
        } catch (err) {
          return { text: `S23 rejected: ${cut(err)}` };
        }
      },
    });

    api.registerCommand({
      name: "lw-s23-report",
      description: "Spike S23: show the runtime call record.",
      handler: async () => {
        const run = rec.s23[rec.s23.length - 1];
        if (!run) return { text: "S23 report: no run yet." };
        const lines = [];
        if (run.bgAbsent && run.mode === "bg") {
          lines.push("bg absent: runInBackgroundContext is missing, the calls ran plain.");
        }
        if (run.spawnError) lines.push(`child spawn error: ${run.spawnError}`);
        for (const arm of ["a", "b"]) {
          const s = run.steps[arm];
          const text = [s.gen, s.fork, s.post].join(" ");
          const expired = /authority expired|request ended/.test(text) ? "yes" : "no";
          lines.push(
            `run ${run.n} ${run.mode} d${run.delay} ${arm} gen=${s.gen} fork=${s.fork} post=${s.post} authority-expired=${expired}`,
          );
        }
        return { text: lines.join("\n").slice(0, 1500) };
      },
    });

    api.registerCommand({
      name: "lw-s17",
      description: "Spike S17: start the tick child.",
      handler: async () => {
        try {
          if (s17Child && s17Child.exitCode === null && s17Child.signalCode === null) {
            return { text: `S17 child already running pid=${s17Child.pid}` };
          }
          const mode = lastS23Mode;
          let started = null;
          inMode(mode, () => {
            started = spawn("python3", ["-B", CHILD, "tick", LOG], {
              shell: false,
              stdio: ["pipe", "ignore", "ignore"],
            });
          });
          s17Child = started;
          counters.s17 += 1;
          started.on("exit", () => {
            if (s17Child === started) s17Child = null;
          });
          log(`spawn form=${mode}`);
          return { text: `S17 started pid=${started.pid} form=${mode}` };
        } catch (err) {
          return { text: `S17 error: ${cut(err)}` };
        }
      },
    });

    api.registerCommand({
      name: "lw-s17-report",
      description: "Spike S17: show the stop path log.",
      handler: async () => {
        try {
          const lines = existsSync(LOG) ? readFileSync(LOG, "utf8").split("\n").filter(Boolean) : [];
          const tail = lines.slice(-12);
          let pid = null;
          for (const line of lines) {
            const m = /(?:child=|child-exit \w+ )(\d+)/.exec(line);
            if (m) pid = Number(m[1]);
          }
          let alive = "none";
          if (pid !== null) {
            try {
              process.kill(pid, 0);
              alive = "yes";
            } catch (err) {
              alive = err && err.code === "EPERM" ? "yes" : "no";
            }
          }
          return {
            text: `S17 log, last ${tail.length} lines\n${tail.join("\n")}\nlast pid=${pid ?? "none"} alive: ${alive}`.slice(
              0,
              1500,
            ),
          };
        } catch (err) {
          return { text: `S17 report error: ${cut(err)}` };
        }
      },
    });

    // S17 lifecycle wiring. Each stop path is feature-detected and logged.
    log("register");
    api.registerService({
      id: "lw-s17-service",
      start() {
        log("service.start");
      },
      stop() {
        log("service.stop");
        stopChild("service");
      },
    });
    if (typeof api.on === "function") {
      api.on("gateway_stop", () => {
        log("gateway_stop");
        stopChild("gateway_stop");
      });
    } else {
      log("on-missing");
    }
    if (typeof api.lifecycle?.onDispose === "function") {
      api.lifecycle.onDispose(() => {
        log("onDispose");
        stopChild("onDispose");
      });
    }
    if (api.lifecycle?.signal && typeof api.lifecycle.signal.addEventListener === "function") {
      api.lifecycle.signal.addEventListener(
        "abort",
        () => {
          log("signal.abort");
          stopChild("signal");
        },
        { once: true },
      );
    }
  },
};
