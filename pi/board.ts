/** Pure helpers for driving an OpenSwarm board through the `openswarm` command line. */

export const OPENSWARM_BIN: string = process.env.OPENSWARM_BIN ?? "openswarm";

export type BoardMessage = { seq: number; agent: string; text: string; channel?: string };

/** A member row as `state.json` keeps it, narrowed to what the wake rules read. */
export type WorkerRow = { role?: string; state?: string; park_wake?: unknown };

/** Flags a verb takes: a repeated flag is an array, a bare one is true. */
export type FlagValue = string | number | boolean | Array<string | number>;
export type Opts = Record<string, FlagValue | undefined>;

const MENTION_RE = /(?<![A-Za-z0-9_@#.\/-])@([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])/g;
const CHANNEL_MENTION_RE = /(?<![A-Za-z0-9_@#.\/-])@#([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])/g;
const FYI_RE = /(?<![A-Za-z0-9_])fyi\s*[:：]?\s*((?:@#?[A-Za-z][A-Za-z0-9_-]*[\s,，、/;；]*)+)/gi;

const ROSTER = [
  ["working", "●"],
  ["starting", "◐"],
  ["waiting", "○"],
  ["killed", "×"],
] as const;

/**
 * Flags the command line fills from one list rather than from repeats (`src/openswarm/cli.py`: a
 * `nargs="+"` store), where a second `--flag` would silently replace the first.
 */
const MULTI_VALUE = new Set(["seqs"]);

/** argv for one `openswarm` verb, for execFile: never shell-quoted, never one string. */
export function cliCommand(
  verb: string,
  args: string[] = [],
  opts: Opts = {},
): string[] {
  const argv = [verb, ...args];
  for (const [key, value] of Object.entries(opts)) {
    if (value === undefined || value === false) continue;
    if (Array.isArray(value)) {
      if (MULTI_VALUE.has(key)) argv.push(`--${key}`, ...value.map(String));
      else for (const item of value) argv.push(`--${key}`, String(item));
      continue;
    }
    if (value === true) argv.push(`--${key}`);
    else argv.push(`--${key}`, String(value));
  }
  return argv;
}

/**
 * argv for one post: the swarm as a named flag and the text after `--`, so a post that starts with a
 * dash cannot be taken for the swarm id (issue #25). Named flags go before `--`, which is where
 * argparse stops reading options, so the text arrives whole whatever it starts with.
 */
export function postCommand(swarmId: string, text: string, opts: Opts = {}): string[] {
  return cliCommand("post", [], swarmId ? { ...opts, swarm: swarmId } : opts).concat("--", text);
}

export function parseJson(stdout: string): any {
  try {
    return JSON.parse(stdout);
  } catch (err) {
    throw new Error(`openswarm did not print JSON (${(err as Error).message}); tail: ${stdout.slice(-200)}`);
  }
}

function collect(re: RegExp, text: string): Set<string> {
  const found = new Set<string>();
  for (const hit of text.matchAll(re)) found.add(hit[1].toLowerCase());
  return found;
}

/** The text that calls members to act, and the runs after "fyi" that only inform. */
function splitFyi(text: string): { act: string; fyi: string } {
  const runs: string[] = [];
  const act = text.replace(FYI_RE, (_whole, run: string) => {
    runs.push(run);
    return " ";
  });
  return { act, fyi: runs.join(" ") };
}

function oneLine(text: string): string {
  return text.replace(/[\r\n]+/g, " ").trim();
}

export function renderPost(msg: BoardMessage): string {
  const targets = [...collect(MENTION_RE, msg.text)].sort();
  const to = targets.length ? ` → ${targets.map((n) => "@" + n).join(" ")}` : "";
  const chan = msg.channel && msg.channel !== "main" ? ` #${msg.channel}` : "";
  return `#${msg.seq} [${msg.agent}]${to}${chan}  ${oneLine(msg.text)}`;
}

/** `state.json` keeps members as a name-keyed map, `openswarm status --json` as a list of rows. */
export type RosterMember = { name?: string; role?: string; state?: string };

export function rosterLine(state: { members: Record<string, RosterMember> | RosterMember[] }): string {
  const counts: Record<string, number> = {};
  for (const member of Object.values(state.members)) {
    if (member.role === "coordinator" || !member.state) continue;
    counts[member.state] = (counts[member.state] ?? 0) + 1;
  }
  const total = Object.values(counts).reduce((seen, n) => seen + n, 0);
  if (!total) return "(no workers)";
  return ROSTER.map(([label, glyph]) => `${glyph} ${counts[label] ?? 0} ${label}`).join("  ");
}

/** Does this post call on `name` to act? The rule the board tools and the daemon use. */
export function concerns(name: string, msg: { agent: string; text: string }, channels: string[] = []): boolean {
  if (msg.agent === name) return false;
  const { act } = splitFyi(msg.text);
  const named = collect(MENTION_RE, act);
  if (named.has("all") || named.has(name.toLowerCase())) return true;
  const group = name.replace(/-\d+$/, "");
  if (group !== name && named.has(group)) return true;
  const subscribed = new Set(channels.map((c) => c.toLowerCase()));
  for (const channel of collect(CHANNEL_MENTION_RE, act)) {
    if (channel !== "main" && subscribed.has(channel)) return true;
  }
  return false;
}

/** Members a coordinator waits on: workers that have not ended. */
export function liveWorkers(members: Record<string, WorkerRow>): WorkerRow[] {
  return Object.values(members || {}).filter((m) => m && m.role === "worker" && m.state !== "killed");
}

/**
 * Is the swarm quiet in the way that makes a coordinator unnecessary? Every live worker parked, and
 * none holding the wake the park guard promised it (`store.py`: `about_to_wake`), which is a turn
 * that is already coming.
 */
export function allQuiet(members: Record<string, WorkerRow>): boolean {
  const live = liveWorkers(members);
  if (!live.length) return false;
  return live.every((m) => m.state === "waiting" && !m.park_wake);
}

/** Quiet passes before an idle board may nudge the coordinator: one read can catch a worker mid-flip. */
export const IDLE_STABLE_PASSES = 2;
/** Floor between two nudges, so a board that keeps moving cannot storm the session. */
export const IDLE_COOLDOWN_MS = 120_000;

/**
 * Should this quiet pass wake the coordinator? The board has to have moved since the last nudge
 * (`head` past `lastHead`), nothing in that stretch may have called on it (the mention path already
 * woke it), the quiet has to have held, and the cooldown has to have passed.
 */
export function idleWakeDue(gate: {
  head: number;
  lastHead: number;
  lastAt: number;
  now: number;
  stable: number;
  addressed: boolean;
}): boolean {
  if (gate.addressed) return false;
  if (gate.stable < IDLE_STABLE_PASSES) return false;
  if (gate.head <= gate.lastHead) return false;
  return gate.now - gate.lastAt >= IDLE_COOLDOWN_MS;
}

/** The nudge itself: one line, with the roster and the post nobody answered. */
export function idleWakeLine(input: { head: number; since: number; posts: BoardMessage[]; roster: string }): string {
  const last = input.posts[input.posts.length - 1];
  const shown = last ? renderPost(last) : "";
  const cut = shown.length > 180 ? `${shown.slice(0, 180)}…` : shown;
  return `[idle] board head #${input.head} · ${input.roster} · nothing addressed you since #${input.since}${cut ? ` · ${cut}` : ""}`;
}

/**
 * Does a post need this member? A mention reaches it from any channel; `anyPost` is the
 * `mentions_only: false` stance, which adds every other post inside the member's view. Same shape as
 * `wakes_for` (`src/openswarm/store.py`): addressed first, visibility only as the extra branch.
 */
export function notices(name: string, msg: BoardMessage, channels: string[] = [], anyPost = false): boolean {
  if (msg.agent === name) return false;
  const chan = (msg.channel || "main").toLowerCase();
  const inView = chan === "main" || channels.some((c) => c.toLowerCase() === chan);
  return concerns(name, msg, channels) || (anyPost && inView);
}

/** Where the session stands on the board, in the one line a turn starts with. */
export function headLine(head: number, read: number): string {
  const unseen = Math.max(0, head - read);
  return `[board] head #${head}, read #${read}${unseen ? ` (${unseen} unseen)` : ""}`;
}

function hasVisibleText(message: { content?: unknown }): boolean {
  const parts = Array.isArray(message.content) ? message.content : [];
  return parts.some((part) => {
    const item = part as { type?: string; text?: string };
    return Boolean(item) && item.type === "text" && Boolean(String(item.text || "").trim());
  });
}

/** A prompt from the person opens the wait for an answer; an assistant message with text closes it. */
export function replyAwaiting(pending: boolean, message: { role?: string; content?: unknown }): boolean {
  if (message.role === "user") return true;
  if (message.role === "assistant" && hasVisibleText(message)) return false;
  return pending;
}

/** What a `swarm_wait` is answered with while the person is still waiting for a reply, or "" to park. */
export function userWaitReminder(pending: boolean): string {
  if (!pending) return "";
  return "[wait-skipped] the user asked and you have not answered yet: swarm_wait parks this session and they "
    + "see nothing. Reply to them first, then park with swarm_wait.";
}

/** Posts after `since`, oldest first; blank and unparseable lines are skipped. */
export function readNew(boardText: string, since: number): BoardMessage[] {
  const rows: BoardMessage[] = [];
  for (const line of boardText.split("\n")) {
    if (!line.trim()) continue;
    let msg: BoardMessage;
    try {
      msg = JSON.parse(line);
    } catch {
      continue;
    }
    if (msg && typeof msg.seq === "number" && typeof msg.text === "string" && msg.seq > since) rows.push(msg);
  }
  return rows.sort((a, b) => a.seq - b.seq);
}
