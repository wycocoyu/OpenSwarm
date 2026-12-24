/** Pure helpers for driving an OpenSwarm board through the `openswarm` command line. */

export const OPENSWARM_BIN: string = process.env.OPENSWARM_BIN ?? "openswarm";

export type BoardMessage = { seq: number; agent: string; text: string; channel?: string };

const MENTION_RE = /(?<![A-Za-z0-9_@#.\/-])@([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])/g;
const CHANNEL_MENTION_RE = /(?<![A-Za-z0-9_@#.\/-])@#([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])/g;
const FYI_RE = /(?<![A-Za-z0-9_])fyi\s*[:：]?\s*((?:@#?[A-Za-z][A-Za-z0-9_-]*[\s,，、/;；]*)+)/gi;

const ROSTER = [
  ["working", "●"],
  ["starting", "◐"],
  ["waiting", "○"],
  ["killed", "×"],
] as const;

/** argv for one `openswarm` verb, for execFile: never shell-quoted, never one string. */
export function cliCommand(
  verb: string,
  args: string[] = [],
  opts: Record<string, string | number | boolean | undefined> = {},
): string[] {
  const argv = [verb, ...args];
  for (const [key, value] of Object.entries(opts)) {
    if (value === undefined || value === false) continue;
    if (value === true) argv.push(`--${key}`);
    else argv.push(`--${key}`, String(value));
  }
  return argv;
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
