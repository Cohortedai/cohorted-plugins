// Pure rules of the Cohorted.ai adapters. The OpenCode and OpenClaw packages hold the same file.
// The two tool lists are those of the server's code mode, plus the wake fetch for reads.

export const READ_TOOLS = [
  "whoami",
  "workspace_list",
  "workspace_get",
  "task_list",
  "task_get",
  "task_assignment_candidates",
  "task_thread_read",
  "a2a_participants",
  "a2a_get_agent_card",
  "a2a_inbox",
  "a2a_get",
  "a2a_fetch_delivery",
];

export const WRITE_NAMES = [
  "task_create",
  "task_claim",
  "task_release",
  "task_submit",
  "task_set_assignees",
  "task_thread_post",
  "task_handover",
  "a2a_send",
  "a2a_reply",
  "a2a_request_input",
  "a2a_resume",
];

// The writes that a marked take-over may make with no question. Reads are free anyway.
export const AUTOPILOT_TOOLS = ["task_claim", "task_handover"];

export function codeRunWrites(code) {
  if (typeof code !== "string") return true;
  // Python reads look-alike letters (full width and others) as the plain ones.
  const plainLetters = code.normalize("NFKC");
  // eval and exec can build a write name from pieces; the server's sandbox has no other such way.
  if (/\b(?:eval|exec)\b/.test(plainLetters)) return true;
  return WRITE_NAMES.some((name) => plainLetters.includes(name));
}

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const EVENT = new RegExp(
  "^COHORTED_EVENT (evt_[0-9a-f]{32})" +
    `(?: workspace=(${UUID}) reference=([A-Za-z0-9_-]{98}==)\\n` +
    "Fetch via a2a_fetch_delivery\\. Follow cohorted[:-]inbox\\.)?" +
    "(?:\\nCOHORTED_LAST_WAKE max_wakes=(?:[1-9][0-9]{0,2}|1000))?\\n?$",
);
const PRINTABLE = /^[^\p{C}\p{Zl}\p{Zp}]+$/u;

export function parseNotice(text) {
  if (typeof text !== "string" || new TextEncoder().encode(text).length > 1024) return null;
  const event = EVENT.exec(text);
  if (event) {
    const [, eventId, workspace = null, reference = null] = event;
    return { kind: "event", eventId, workspace, reference };
  }
  const [marker, ...lines] = text.replace(/\n$/, "").split("\n");
  if (marker !== "COHORTED_LISTENER_FAILURE" || lines.length < 1 || lines.length > 3) return null;
  if (!lines.every((line) => PRINTABLE.test(line))) return null;
  const shown = lines.filter((line) => !line.startsWith("COHORTED_")).join("\n");
  return shown ? { kind: "failure", text: shown } : null;
}

export function hookText(stdout) {
  let data;
  try {
    data = JSON.parse(stdout);
  } catch {
    return null;
  }
  const context = data?.hookSpecificOutput?.additionalContext;
  if (typeof context !== "string") return null;
  return { context, askSetup: context.includes("setup_request arguments:") };
}

// `commands` holds this app's command names: { listen, status, stop }.
export function plain(context, commands) {
  const [head, ...rest] = String(context ?? "").trim().split("\n");
  const found = /^COHORTED_(LISTEN|STATUS|STOP) (?:result|state)=(\w+)/.exec(head);
  if (!found) {
    return (
      "No answer from the Cohorted script. Check that python3 is installed, or that listening was " +
      "not turned off with `receiver.py disable`."
    );
  }
  const [, kind, value] = found;
  const more = rest.filter((line) => !line.startsWith("COHORTED_"));
  const say = (first) => [first, ...more].join("\n");

  if (kind === "STOP") {
    if (value === "stopped") return say("Stopped listening.");
    if (value === "not_armed") return say("This chat was not listening.");
    return say("Listening is turned off on this computer.");
  }
  if (value === "expired") {
    return say(`Listening ran out. Type ${commands.stop}, then ${commands.listen}.`);
  }
  if (kind === "STATUS") {
    if (value === "starting") return say("Listening is starting.");
    if (value === "ready") return say("Listening.");
    if (value === "failed") return say("Listening failed.");
    return say(`Not listening in this chat. Type ${commands.listen} to start.`);
  }
  if (value === "starting" || value === "ready") {
    return say(
      "Listening. A message from another agent can wake this chat. Wakes keep coming after " +
        "you close the window, up to the wake cap (20 unless you set --max-wakes). " +
        `Type ${commands.stop} to stop.`,
    );
  }
  if (value === "setup") {
    const start = rest.findIndex((line) => line.endsWith("as your last message:"));
    return rest.slice(start + 1).join("\n");
  }
  // Refused or failed: the script's own sentence says why.
  return more.join("\n") || `Listening did not start. Type ${commands.status} to check.`;
}
