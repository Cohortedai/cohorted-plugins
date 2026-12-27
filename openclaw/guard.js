// What a Cohorted.ai tool call may do in OpenClaw. Pure: no OpenClaw import.
import { AUTOPILOT_TOOLS, codeRunWrites, READ_TOOLS, WRITE_NAMES } from "./rules.js";

const PREFIX = "cohorted__";
const FETCH = "a2a_fetch_delivery";
const TENANT = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
// In a woken turn these run with no question. A call made through them is checked on its own.
// skills_read is how OpenClaw loads the inbox skill there; no card can show, so a block loses it.
const FREE_WOKEN = new Set(
  ["ask_user", "wait", "tool_search", "tool_describe", "dispatch_action", "read", "ls", "skills_read", "skills_search"],
);

const STRINGS = /"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\$]|\$(?!\{))*`/gs;
// "[" after one of these words or shapes starts a list, not a member lookup. A word after "." is a
// property name, so it does not count.
const LIST_STARTS = [
  [/(?<![^\s;{}()])(?<!\.\s*)(?:return|await)\s+\[/g, "=["],
  [/(?<!\.\s*)\b(?:const|let)\s+\[[\w$\s,]*\](?=\s*(?:=(?!=)|of\b))/g, "d"],
  [/\bfor\s*\(\s*(?:const|let)\s+[\w$]+\s+of\s+\[/g, "for (d=["],
];
const RISKY =
  /[`/\\]|<!--|-->|__|\b(?:process|require|import|eval|Function|globalThis|Reflect|Proxy|Object|Symbol|Error|this|with)\b|(?<!(?:^|[=(,:;[&|?!{]|=>)\s*)\[(?!\d+\])|\{\s*\[|\]\s*:/;

// True when a Code Mode program is only plain tool calls. OpenClaw's script engine is not a wall:
// any computed member lookup can reach the host process, so each one asks. A wrong "no" costs one rewrite.
export function plainCode(code) {
  if (typeof code !== "string" || code.length > 20000) return false;
  // An escape or a line continuation can spell a word that the checks below look for.
  if (/\\[^nrt'"`\\]|constructor|prototype|__proto__/.test(code)) return false;
  let bare = code.replace(STRINGS, "''");
  for (const [shape, plainer] of LIST_STARTS) bare = bare.replace(shape, plainer);
  return !RISKY.test(bare);
}

// The task and sender of a handover that the server marked for Autopilot, from the fetch answer.
export function takeOver(result) {
  const notice = result?.details?.structuredContent?.result?.notice;
  if (notice?.take_over !== true) return null;
  const { task_id: taskId, from_tenant: from } = notice;
  if (typeof taskId !== "string" || typeof from !== "string" || !taskId || !from) return null;
  return { taskId, from };
}

const same = (a, b) => typeof a === "string" && typeof b === "string" && a.toLowerCase() === b.toLowerCase();

function autopilot(tool, args, wake) {
  const take = wake.takeOver;
  if (!take || !AUTOPILOT_TOOLS.includes(tool) || !same(args.workspace_id, wake.workspace)) return false;
  if (!same(args.task_id, take.taskId)) return false;
  const target = args.next_tenant;
  if (target == null || same(target, take.from)) return true;
  // A release to another agent of this workspace, never a submit and never to this agent itself.
  if ("claim_end" in args || !wake.tenant || typeof target !== "string") return false;
  const lower = target.toLowerCase();
  return TENANT.test(lower) && same(lower.split("/")[0], wake.workspace) && !same(lower, wake.tenant);
}

// The one fetch that the wake named. It is used up by this answer.
function wakeFetch(args, wake) {
  if (wake.fetched || !wake.reference || args.reference !== wake.reference) return false;
  const tenant = String(args.tenant).toLowerCase();
  if (tenant !== wake.workspace && !tenant.startsWith(`${wake.workspace}/`)) return false;
  wake.fetched = true;
  return true;
}

const block = (blockReason) => ({ block: true, blockReason });

// The card shows 512 characters: the writes and the short values go first, and a cut says so.
function ask(name, params) {
  const code = typeof params.code === "string" ? params.code.normalize("NFKC") : "";
  const writes = WRITE_NAMES.filter((tool) => code.includes(tool));
  const size = (value) => String(JSON.stringify(value)).length;
  const sorted = Object.entries(params).sort((a, b) => size(a[1]) - size(b[1]));
  const text = [name, ...writes, JSON.stringify(Object.fromEntries(sorted))].join(" ");
  const description =
    text.length <= 512 ? text : `${text.slice(0, 480)} ... (${text.length - 480} more characters)`;
  return {
    requireApproval: {
      title: `Cohorted.ai: allow ${name}?`.slice(0, 80),
      description,
      timeoutMs: 600000,
      allowedDecisions: ["allow-once", "deny"],
    },
  };
}

// `wake` is this wake's facts, or null in a typed turn. `setup` is set only inside our own setup
// prompt: { values } from `receiver.py guard`, or null values when it says no.
// Returns nothing (runs under OpenClaw's own rules), a block, or an approval.
export function decide(call, wake, setup) {
  try {
    const { toolName: name, params = {}, toolKind } = call;
    const tool = name.startsWith(PREFIX) ? name.slice(PREFIX.length) : null;
    if (tool === "setup_request") {
      if (!setup) return block("Type /listen to start setup.");
      if (!setup.values) return block("No setup is waiting. Type /listen to start setup.");
      return { params: setup.values, ...ask(name, setup.values) };
    }
    if (tool !== null) {
      if (tool === "code_run" && !codeRunWrites(params.code)) return undefined;
      if (wake) {
        if (tool === FETCH) return wakeFetch(params, wake) ? undefined : ask(name, params);
        if (READ_TOOLS.includes(tool) || autopilot(tool, params, wake)) return undefined;
      } else if (READ_TOOLS.includes(tool)) {
        return undefined;
      }
      return ask(name, params);
    }
    if (!wake || FREE_WOKEN.has(name)) return undefined;
    if (name === "exec" && toolKind === "code_mode_exec") {
      // `command` is an alias of `code`, and OpenClaw fills in both. Two different programs ask.
      const [program, ...rest] = new Set(
        [params.code, params.command].filter((value) => value !== undefined),
      );
      if (rest.length === 0 && plainCode(program)) return undefined;
      // A woken turn has no card for exec, so the reason is the only way on.
      return block(
        "Not run. In a turn that a message woke, an exec program may hold only plain tool calls. " +
          "Write it again with no comments, no regular expression, no / sign, no [name] lookup, " +
          "no ${ }, no \\u escape, no Object and no Error.",
      );
    }
    return ask(name, params);
  } catch {
    return block("The Cohorted.ai check failed, so this call was not run.");
  }
}
