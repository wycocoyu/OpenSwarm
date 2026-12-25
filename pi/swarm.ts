/**
 * Pi extension: the OpenSwarm board as native tools, plus a wake for an idle session.
 *
 * Every read and write runs the `openswarm` command through `execFile` with an argument
 * array (never a shell string, so a post cannot break a quote), which keeps the board, the
 * read cursor and the wake rules in one place: the Python package. Identity comes from
 * `$OPENSWARM_DIR` and `$OPENSWARM_MEMBER`, so a worker bound by its launcher needs no
 * arguments at all.
 *
 * `cliCommand` (pi/board.ts) returns the argv after the binary, so `OPENSWARM_BIN` is
 * prefixed here and every call asks for `--json`.
 */

import { execFile } from "node:child_process";
import { closeSync, existsSync, openSync, readFileSync, readSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ToolLoadout, ToolLoadoutChanges } from "@earendil-works/pi-coding-agent";
import {
  OPENSWARM_BIN,
  allQuiet,
  cliCommand,
  concerns,
  headLine,
  idleWakeDue,
  idleWakeLine,
  notices,
  parseJson,
  postCommand,
  readNew,
  renderPost,
  replyAwaiting,
  rosterLine,
  userWaitReminder,
  type BoardMessage,
  type Opts,
  type WorkerRow,
} from "./board.ts";

const INSTALL_HINT =
  "the openswarm command was not found. Install it with " +
  "`uv tool install git+https://github.com/neumyor/OpenSwarm` (see INSTALL.md), " +
  "or point OPENSWARM_BIN at it.";

/** How much of board.jsonl the watcher rereads each pass. */
const TAIL_BYTES = 256 * 1024;
const WATCH_INTERVAL_MS = 2000;
const CALL_TIMEOUT_MS = 20000;
/** Starting an agent is slower than a read: it prepares a workspace and posts a brief. */
const ADD_TIMEOUT_MS = 60000;
const NEW_SWARM_TIMEOUT_MS = 30000;
/** Posts one wake message carries. */
const WAKE_LIMIT = 20;
/** Lines a rendered result shows before it is cut. */
const RENDER_LIMIT = 30;

/**
 * What this surface offers: the 14 actions of the MCP `swarm` tool (`src/openswarm/server.py`) plus
 * the two verbs only the command line has (`stop`, `new-swarm`). `tests/js/parity.test.mjs` fails if
 * the two lists drift apart.
 */
export const ACTIONS = ["add", "status", "kill", "stop", "revive", "model", "models", "limits", "title",
  "channel", "list", "resume", "guide", "lessons", "plan", "new-swarm"] as const;

/** Every parameter the MCP `swarm` tool takes, plus the two this surface adds (`all`, `folder`). */
export const SWARM_PARAMETERS = {
  type: "object",
  properties: {
    action: { type: "string", enum: [...ACTIONS], description: "What to do." },
    swarm_id: { type: "string", description: "Swarm to act on (see `list`). Omit for the one this session is bound to." },
    name: { type: "string", description: "Member for add, kill, stop, revive, model or limits. `all` means every one." },
    brief: { type: "string", description: "For add: what that member owns and what done looks like." },
    backend: { type: "string", description: "For add or resume: which agent CLI runs it. See `models`." },
    model: { type: "string", description: "For add or model: model id for that backend." },
    effort: { type: "string", description: 'For add or model: reasoning effort; "" goes back to the CLI default.' },
    cwd: { type: "string", description: "For add: folder the worker works in." },
    tasks: { type: "array", items: { type: "string" }, description: "For add: one slice per worker (<name>-1..-k); brief is the shared part." },
    n: { type: "number", description: "For add: how many copies of `name` to start." },
    fork: { type: "string", description: 'For add: start from "<member>" or "coordinator" instead of cold.' },
    workspace: { type: "string", description: "For add: inherit (default) | worktree | clone." },
    channels: { type: "array", items: { type: "string" }, description: "For add: channels to put the worker in." },
    limits: { type: "object", description: "For add or limits: minutes {stall_minutes, grace_minutes, max_minutes}." },
    op: { type: "string", enum: ["create", "subscribe", "unsubscribe", "list", "archive"], description: "For channel." },
    channel: { type: "string", description: "For channel: which one; for post and read: where to post or what to read." },
    topic: { type: "string", description: "For channel create: what the channel is for." },
    title: { type: "string", description: "For title: rename the swarm; for new-swarm: its name." },
    text: { type: "string", description: "For lessons: replace the cross-swarm lessons with this text." },
    plan: { type: "object", description: "For plan: what to save {goal, tasks, threads: [{id, title, goal, members}]}. Omit to read the plan on disk." },
    all: { type: "boolean", description: "For kill, stop, revive, model or limits: every member that fits, not one name." },
    folder: { type: "string", description: "For new-swarm: folder the swarm works in (default: this session's)." },
  },
  required: ["action"],
  additionalProperties: false,
};

/** Every parameter the MCP `read_board` tool takes. */
export const READ_BOARD_PARAMETERS = {
  type: "object",
  properties: {
    swarm_id: { type: "string", description: "Swarm to read (see `list`). Omit for the one this session is bound to." },
    since: { type: "number", description: "Read posts after this number. Omit for your cursor." },
    limit: { type: "number", description: "Most posts to return." },
    seqs: { type: "array", items: { type: "number" }, description: "These posts and no others." },
    channel: { type: "string", description: 'One channel, or "*" for all of them.' },
    status: { type: "boolean", description: "Show the roster instead of posts." },
  },
  additionalProperties: false,
};

const BOARD_TOOLS = new Set(["swarm", "post_message", "read_board", "swarm_wait"]);

type Outcome = { ok: boolean; text: string; data: unknown };
type BoardPost = BoardMessage;
type Renderable = { details?: unknown; content?: unknown };
type Themeish = { fg?: (kind: string, text: string) => string };
type BoardArgs = {
  action?: string;
  swarm_id?: string;
  name?: string;
  brief?: string;
  backend?: string;
  model?: string;
  effort?: string;
  cwd?: string;
  tasks?: string[];
  n?: number;
  fork?: string;
  workspace?: string;
  channels?: string[];
  limits?: Record<string, number>;
  plan?: Record<string, unknown>;
  op?: string;
  topic?: string;
  title?: string;
  text?: string;
  folder?: string;
  all?: boolean;
  channel?: string;
  since?: number;
  limit?: number;
  seqs?: number[];
  status?: boolean;
  mentions_only?: boolean;
  timeout?: number;
};
type State = {
  id?: string;
  head?: number;
  channels?: Record<string, unknown>;
  members?: Record<string, WorkerRow & { channels?: unknown; last_read_seq?: unknown }>;
};
type Payload = {
  swarm_id?: string;
  you_have_read?: unknown;
  watch?: unknown;
  board?: unknown;
  members?: unknown;
  messages?: unknown;
  seq?: unknown;
  channel?: unknown;
  wakes?: unknown;
  status?: unknown;
};

/** Swarm directories live under $OPENSWARM_HOME, and ~/.openswarm is that default. */
function home(): string {
  return (process.env.OPENSWARM_HOME || "").trim() || join(homedir(), ".openswarm");
}

/** Is the command reachable? A bare name is left to PATH, whose miss the run reports. */
function installed(): boolean {
  return Boolean(OPENSWARM_BIN) && (OPENSWARM_BIN.includes("/") ? existsSync(OPENSWARM_BIN) : true);
}

function why(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Boundary: tool arguments arrive from the model, so read them through one narrow shape. */
function params(raw: unknown): BoardArgs {
  return raw && typeof raw === "object" ? (raw as BoardArgs) : {};
}

function fields(raw: unknown): Payload {
  return raw && typeof raw === "object" ? (raw as Payload) : {};
}

/** Drop what the caller left out, so a verb never sees an empty or false flag. */
function only(opts: Opts): Opts {
  const out: Opts = {};
  for (const [key, value] of Object.entries(opts)) {
    if (value === undefined || value === null || value === "" || value === false) continue;
    if (Array.isArray(value) && !value.length) continue;
    out[key] = value;
  }
  return out;
}

function execFileAsync(argv: string[], timeoutMs: number, signal: AbortSignal | undefined): Promise<{ out: string; failure: string }> {
  return new Promise((done) => {
    execFile(
      OPENSWARM_BIN,
      argv,
      { timeout: timeoutMs, killSignal: "SIGKILL", maxBuffer: 8 * 1024 * 1024, ...(signal ? { signal } : {}) },
      (error, stdout, stderr) => {
        if (error && (error as NodeJS.ErrnoException).code === "ENOENT") {
          done({ out: "", failure: "missing" });
          return;
        }
        if (error && !stdout) {
          done({ out: "", failure: String(stderr || error.message) });
          return;
        }
        done({ out: String(stdout || ""), failure: error ? String(stderr || error.message) : "" });
      },
    );
  });
}

/** One assembled argv, its JSON parsed, or the reason there is none. */
async function run(argv: string[], verb: string, timeoutMs: number, signal: AbortSignal | undefined): Promise<Outcome> {
  if (!installed()) return { ok: false, text: INSTALL_HINT, data: null };
  const ran = await execFileAsync(argv, timeoutMs, signal);
  if (ran.failure === "missing") return { ok: false, text: INSTALL_HINT, data: null };
  let data: unknown = null;
  if (ran.out.trim()) {
    try {
      data = parseJson(ran.out);
    } catch (error) {
      return { ok: false, text: `openswarm ${verb}: ${why(error)}`, data: null };
    }
  }
  if (data !== null && data !== undefined) return { ok: !ran.failure, text: JSON.stringify(data), data };
  if (ran.failure) return { ok: false, text: `openswarm ${verb} failed: ${ran.failure}`, data: null };
  return { ok: true, text: ran.out.trim() || `openswarm ${verb}: nothing to show`, data: null };
}

/** One openswarm verb, always with --json. */
function call(
  verb: string,
  args: string[] = [],
  opts: Opts = {},
  timeoutMs = CALL_TIMEOUT_MS,
  signal: AbortSignal | undefined = undefined,
): Promise<Outcome> {
  let argv: string[];
  try {
    argv = cliCommand(verb, args, only({ json: true, ...opts }));
  } catch (error) {
    return Promise.resolve({ ok: false, text: `openswarm ${verb}: ${why(error)}`, data: null });
  }
  return run(argv, verb, timeoutMs, signal);
}

/** Model-facing text plus the parsed payload, so renderers and scripts skip the JSON. */
function toPi(outcome: Outcome) {
  const structured = outcome.data === null || outcome.data === undefined ? undefined : outcome.data;
  return {
    content: [{ type: "text" as const, text: outcome.text }],
    details: structured ?? { text: outcome.text },
    ...(structured === undefined ? {} : { structuredContent: structured }),
    ...(outcome.ok ? {} : { isError: true }),
  };
}

/** The last stretch of the board file, starting at a line boundary. */
function tail(path: string): string {
  try {
    const size = statSync(path).size;
    if (size <= TAIL_BYTES) return readFileSync(path, "utf8");
    const fd = openSync(path, "r");
    try {
      const buffer = Buffer.alloc(TAIL_BYTES);
      readSync(fd, buffer, 0, TAIL_BYTES, size - TAIL_BYTES);
      const text = buffer.toString("utf8");
      return text.slice(text.indexOf("\n") + 1);
    } finally {
      closeSync(fd);
    }
  } catch {
    // boundary: a swarm just created has no board yet; an empty tail simply means nothing new.
    return "";
  }
}

function readState(dir: string): State {
  try {
    return JSON.parse(readFileSync(join(dir, "state.json"), "utf8")) as State;
  } catch {
    // boundary: the daemon writes state.json in place, so a read can land mid-write.
    return {};
  }
}

function number(value: unknown): number | undefined {
  const n = Number(value);
  return Number.isFinite(n) ? n : undefined;
}

/** The highest post number in a list, 0 when it is empty. */
function highest(posts: BoardPost[]): number {
  return posts.reduce((top, post) => Math.max(top, number(post.seq) ?? 0), 0);
}

function textOf(result: Renderable): string[] {
  const content = Array.isArray(result.content) ? result.content : [];
  for (const part of content) {
    const item = part as { type?: string; text?: string };
    if (item && item.type === "text") return String(item.text || "").split("\n").slice(0, 12);
  }
  return [];
}

/** What a board result looks like: posts one line each, the roster on its own line. */
function lines(result: Renderable, theme: Themeish, fallback: string[]): string[] {
  const data = fields(result.details);
  const muted = (text: string) => (typeof theme.fg === "function" ? theme.fg("muted", text) : text);
  if (Array.isArray(data.messages)) {
    const posts = data.messages as BoardPost[];
    if (!posts.length) return [muted("no posts to show")];
    const shown = posts.slice(0, RENDER_LIMIT).map(renderPost);
    if (posts.length > RENDER_LIMIT) shown.push(muted(`+${posts.length - RENDER_LIMIT} more`));
    return shown;
  }
  if (Array.isArray(data.members) || (data.members && typeof data.members === "object")) return [rosterLine({ members: data.members })];
  const seq = number(data.seq);
  if (seq !== undefined) {
    const list = Array.isArray(data.wakes) && data.wakes.length ? ` -> wakes ${data.wakes.join(", ")}` : "";
    return [muted(`posted #${seq} to #${String(data.channel || "main")}${list}`)];
  }
  if (typeof data.status === "string") return [muted(data.status)];
  return fallback;
}

/** Pi names a server's tools `mcp__<server>__<tool>` (dist/core/mcp-servers.js:38). */
const MCP_BOARD_PREFIX = "mcp__openswarm__";

/**
 * Offer the board once per session.
 *
 * A Pi session can hold these four tools and the same four through pi's `mcp.json` entry, and
 * the model then takes the MCP route (measured 8 calls there, 0 here). An MCP tool returns only
 * while the turn is still open, so a coordinator that picks it waits inside a tool call instead
 * of ending its turn and being woken by the watcher below.
 *
 * `prepareLoadout` is the first point the session's tools are readable: the tool list throws
 * while extensions load (loader.js:112 "Extension runtime not initialized"), and a server's
 * tools arrive when it connects, after this file has run. Hiding a declaration leaves the tool
 * registered and callable and takes it out of what the model is offered (types.d.ts:478-488),
 * and it is read again on every turn, so a session that drops its MCP entry gets it back.
 */
export function oneSurface(loadout: ToolLoadout): ToolLoadoutChanges | undefined {
  const duplicates = loadout.registered.map((tool) => tool.name).filter((name) => name.startsWith(MCP_BOARD_PREFIX));
  return duplicates.length ? { hiddenDeclarations: duplicates } : undefined;
}

export default function openswarm(pi: ExtensionAPI): void {
  let boundDir = (process.env.OPENSWARM_DIR || "").trim();
  let boundId = boundDir ? String(readState(boundDir).id || "").trim() : "";
  let delivered = 0;
  let watcher: ReturnType<typeof setInterval> | undefined;
  let ticking = false;
  /** The stance the last `swarm_wait` took: false `mentions_only` means anything in view counts. */
  let anyPost = false;
  /** Consecutive passes that found every live worker parked, and where the board stood at the last nudge. */
  let quietPasses = 0;
  let nudged = { head: 0, at: 0 };
  /** Set by a prompt from the person, cleared by the first assistant message with visible text. */
  let awaitingReply = false;

  const member = (): string => (process.env.OPENSWARM_MEMBER || "").trim() || "coordinator";

  /** A fresh session starts at its own cursor, so an old board never re-wakes it. */
  function cursorInState(): number {
    const entry = readState(boundDir).members?.[member()];
    return number(entry?.last_read_seq) ?? 0;
  }

  /**
   * Channels a wake depends on. `concerns` has no "sees everything" flag, and the daemon
   * gives the coordinator and the user every channel, so both are passed all of them.
   */
  function channelsOf(): string[] {
    const state = readState(boundDir);
    const open = Object.keys(state.channels || {});
    if (member() === "coordinator" || member() === "user") return open;
    const mine = state.members?.[member()]?.channels;
    return Array.isArray(mine) ? (mine as string[]) : [];
  }

  function startWatch(): void {
    if (!boundDir || watcher) return;
    delivered = Math.max(delivered, cursorInState());
    watcher = setInterval(() => {
      void tick();
    }, WATCH_INTERVAL_MS);
    watcher.unref?.();
  }

  function stopWatch(): void {
    if (watcher) clearInterval(watcher);
    watcher = undefined;
  }

  /** Keep the bound swarm and the local cursor in step with what a command reported. */
  function sync(data: unknown): void {
    const id = String(fields(data).swarm_id || "").trim();
    if (id && id !== boundId) {
      boundId = id;
      boundDir = join(home(), "swarms", id);
      delivered = 0;
    }
    // Whatever a command handed over, this session has seen it, so the local cursor moves past
    // it even when the board does not know this name and reports a cursor of 0.
    const messages = fields(data).messages;
    delivered = Math.max(delivered, highest(Array.isArray(messages) ? (messages as BoardPost[]) : []));
    const read = number(fields(data).you_have_read);
    if (read !== undefined && read > delivered) delivered = read;
    startWatch();
  }

  /**
   * The swarm a call speaks for: the id the model named, else the bound one, so a later swarm cannot
   * be read by accident and a session can still reach another swarm it was told about by `list`.
   */
  function targetArgs(p: BoardArgs = {}): string[] {
    const named = String(p.swarm_id || "").trim();
    const id = named || boundId;
    return id ? [id] : [];
  }

  /**
   * Which member a board read speaks for. With `$OPENSWARM_MEMBER` set the CLI already resolves
   * to it, and `--as` just makes the argv match the local counter. Without it, name the member
   * only when this swarm actually has one: `mark_read` skips a name that is not a member, and a
   * swarm the user leads has no coordinator, so posting as one would be refused.
   */
  function asFlag(): Opts {
    const fromEnv = (process.env.OPENSWARM_MEMBER || "").trim();
    if (fromEnv) return { as: fromEnv };
    return readState(boundDir).members?.[member()] ? { as: member() } : {};
  }

  /**
   * Make this session the swarm's coordinator, so its posts are authored by a member that exists
   * and a worker's `@coordinator [done]` reaches it. A swarm `new-swarm` creates has no
   * coordinator (`user.create` passes `coordinator_backend=None`), and `resume` is the CLI over
   * `team.take_over`. A launched worker already carries `$OPENSWARM_MEMBER`, so it is left alone.
   */
  let claimed = "";
  async function lead(): Promise<void> {
    if (!boundId || claimed === boundId) return;
    claimed = boundId;
    if ((process.env.OPENSWARM_MEMBER || "").trim()) return;
    if (readState(boundDir).members?.coordinator) return;
    await call("resume", [boundId], { backend: "pi" });
  }

  async function board(
    verb: string,
    args: string[] = [],
    opts: Opts = {},
    timeoutMs = CALL_TIMEOUT_MS,
    signal: AbortSignal | undefined = undefined,
  ): Promise<Outcome> {
    const outcome = await call(verb, args, opts, timeoutMs, signal);
    sync(outcome.data);
    return outcome;
  }

  /** A board message that starts a turn here: queued behind a running turn, and a run when idle. */
  function wake(customType: string, content: string, details: Record<string, unknown>): void {
    pi.sendMessage({ customType, content, display: true, details }, { deliverAs: "followUp", triggerTurn: true });
  }

  /**
   * Nudge a coordinator that nothing addressed it while the workers went quiet. An MCP coordinator gets
   * `for_you` on every tool result and can block in `swarm_wait`; this surface ends its turn instead, so
   * a worker that forgets `@coordinator` would otherwise sit on its answer with nobody coming back.
   */
  function considerIdle(): void {
    const state = readState(boundDir);
    const head = number(state.head) ?? 0;
    const members = state.members || {};
    if (!allQuiet(members)) {
      quietPasses = 0;
      return;
    }
    quietPasses += 1;
    const posts = readNew(tail(join(boundDir, "board.jsonl")), nudged.head).filter((post) => post.agent !== member());
    const channels = channelsOf();
    if (!idleWakeDue({
      head,
      lastHead: nudged.head,
      lastAt: nudged.at,
      now: Date.now(),
      stable: quietPasses,
      addressed: posts.some((post) => concerns(member(), post, channels)),
    })) return;
    const since = nudged.head;
    nudged = { head, at: Date.now() };
    quietPasses = 0;
    wake("openswarm_idle", idleWakeLine({ head, since, posts, roster: rosterLine({ members }) }), { head });
  }

  /** A post that reached this member starts a turn; nobody has to type to see it. */
  async function tick(): Promise<void> {
    if (ticking || !boundDir) return;
    ticking = true;
    try {
      const fresh = readNew(tail(join(boundDir, "board.jsonl")), delivered);
      if (fresh.length) {
        const outcome = await call("read", targetArgs(), asFlag());
        const reported = fields(outcome.data).messages;
        const list = Array.isArray(reported) ? (reported as BoardPost[]) : fresh;
        const posts = list.slice(0, WAKE_LIMIT);
        const channels = channelsOf();
        // What this session already injected or showed the model is not new, whoever the board
        // thinks is reading: a swarm the user leads has no coordinator, so its cursor stays 0.
        const mine = posts.filter((post) => post.seq > delivered && notices(member(), post, channels, anyPost));
        delivered = Math.max(delivered, highest(posts), Array.isArray(reported) ? highest(list) : 0);
        sync(outcome.data);
        if (mine.length) {
          wake("openswarm_board", mine.map(renderPost).join("\n"), { posts: mine });
          return;
        }
      }
      considerIdle();
    } catch (error) {
      // boundary: the board can change under a pass; report it and let the next pass catch up.
      console.error(`openswarm board pass: ${why(error)}`);
    } finally {
      ticking = false;
    }
  }

  pi.registerTool({
    name: "swarm",
    label: "Swarm",
    description:
      "Manage the swarm this session is bound to (or `swarm_id` for another one). Actions:\n" +
      "`add`: start a worker (`name`, `brief`, `backend`, `model`, `effort`, `cwd`, `tasks`, `n`,\n" +
      "`fork`, `workspace`, `channels`, `limits`); the brief is posted to it.\n" +
      "`status`: every member, its state, its wake mode and its board positions.\n" +
      "`kill`: end a member, keeping its conversation for `revive` (`all`: every live one).\n" +
      "`stop`: end a member's current turn only.\n" +
      "`revive`: bring back an ended member (`all`: every ended one).\n" +
      "`model`: switch a member's model or effort from its next turn.\n" +
      "`models`: the backends and models a worker can run on.\n" +
      "`limits`: show (`name`) or set (`name`, `limits`) when a turn counts as stuck.\n" +
      "`title`: rename the swarm. `channel`: `op` create|subscribe|unsubscribe|list|archive.\n" +
      "`list`: your swarms, newest first. `resume`: lead a swarm the user started.\n" +
      "`guide`: the coordinator guide. `lessons`: cross-swarm lessons (`text` to replace them).\n" +
      "`plan`: read the saved plan, or write one (`plan`: the goal, one task per worker, threads as a list).\n" +
      "`new-swarm`: start a swarm in a folder (`title`, `folder`) and bind to it.",
    promptSnippet: "Add, stop, end, revive or switch swarm members; channels, titles, limits, guide and lessons.",
    parameters: SWARM_PARAMETERS,
    prepareLoadout: oneSurface,
    async execute(_toolCallId, raw, signal, _onUpdate, ctx) {
      const p = params(raw);
      const action = p.action || "status";
      const target = targetArgs(p);
      if (action === "new-swarm") {
        const made = await board(action, [], only({ title: p.title, folder: p.folder || ctx.cwd }), NEW_SWARM_TIMEOUT_MS, signal);
        await lead();
        return toPi(made);
      }
      if (action === "models" || action === "list" || action === "guide") {
        return toPi(await call(action, [], {}, CALL_TIMEOUT_MS, signal));
      }
      if (action === "lessons") return toPi(await call(action, p.text ? [p.text] : [], {}, CALL_TIMEOUT_MS, signal));
      if (action === "resume") {
        const joined = await board(action, target, only({ backend: p.backend }), NEW_SWARM_TIMEOUT_MS, signal);
        claimed = boundId;
        return toPi(joined);
      }
      if (!target.length) {
        return toPi({ ok: false, text: `swarm ${action} needs a swarm: run action new-swarm first, or set OPENSWARM_DIR`, data: null });
      }
      let opts: Opts = {};
      if (action === "add") {
        opts = only({
          name: p.name,
          brief: p.brief,
          backend: p.backend,
          model: p.model,
          effort: p.effort,
          cwd: p.cwd,
          tasks: p.tasks,
          n: p.n,
          fork: p.fork,
          workspace: p.workspace,
          channel: p.channels,
          limits: p.limits ? JSON.stringify(p.limits) : undefined,
        });
      } else if (action === "kill" || action === "stop" || action === "revive" || action === "model" || action === "limits") {
        opts = only({
          name: p.all ? "all" : p.name,
          model: action === "model" ? p.model : undefined,
          effort: action === "model" ? p.effort : undefined,
          limits: action === "limits" && p.limits ? JSON.stringify(p.limits) : undefined,
        });
      } else if (action === "channel") {
        opts = only({ op: p.op, channel: p.channel, topic: p.topic, name: p.name });
      } else if (action === "title") {
        opts = only({ title: p.title });
      } else if (action === "plan") {
        opts = only({ plan: p.plan ? JSON.stringify(p.plan) : undefined });
      }
      const timeout = action === "add" ? ADD_TIMEOUT_MS : CALL_TIMEOUT_MS;
      return toPi(await board(action, target, opts, timeout, signal));
    },
  });

  pi.registerTool({
    name: "post_message",
    label: "Post to board",
    description:
      "Post a message to the swarm's shared board. Start it with @name for each member who must act " +
      "next (@coordinator, a worker, @all, or @#channel): only those are woken. Members who only need " +
      "to know go after `fyi` (`fyi @a @b`). Cite earlier posts by number (#12) instead of repeating them.\n" +
      "`channel`: where to post (default: your home channel, else main).",
    promptSnippet: "Post a message to the swarm board; @name wakes that member.",
    parameters: {
      type: "object",
      properties: {
        swarm_id: { type: "string", description: "Swarm to post to (see the swarm tool's `list`). Omit for the bound one." },
        text: { type: "string", description: "The post." },
        channel: { type: "string", description: "Channel to post to. Omit for your home channel." },
      },
      required: ["text"],
      additionalProperties: false,
    },
    prepareLoadout: oneSurface,
    async execute(_toolCallId, raw, signal) {
      const p = params(raw);
      const text = String(p.text || "").trim();
      const argv = postCommand(targetArgs(p)[0] || "", text, only({ json: true, ...asFlag(), channel: p.channel }));
      const outcome = await run(argv, "post", CALL_TIMEOUT_MS, signal);
      sync(outcome.data);
      return toPi(outcome);
    },
  });

  pi.registerTool({
    name: "read_board",
    label: "Read board",
    description:
      "Read posts from the board, oldest first. By default the posts in your view that you have not " +
      "read yet, and your cursor moves past them.\n" +
      "`since`: read everything after that post number (0 = from the start).\n" +
      "`limit`: most posts to return.\n" +
      "`seqs`: these posts and no others.\n" +
      "`channel`: one channel's posts, or `*` for all of them.\n" +
      "`status`: instead of posts, every member's state, wake mode and board positions.",
    promptSnippet: "Read unseen board posts, or the roster with status.",
    parameters: READ_BOARD_PARAMETERS,
    prepareLoadout: oneSurface,
    async execute(_toolCallId, raw, signal) {
      const p = params(raw);
      const read = only({
        ...asFlag(), since: p.since, limit: p.limit, seqs: p.seqs, channel: p.channel, status: p.status,
      });
      return toPi(await board("read", targetArgs(p), read, CALL_TIMEOUT_MS, signal));
    },
  });

  pi.registerTool({
    name: "swarm_wait",
    label: "Wait for board",
    description:
      "Wait for the next post that concerns you. Pass the highest post number you have actually read " +
      "as `since`, not the board head. `mentions_only` true (the default) wakes you only for @you, @all " +
      "or @#your-channel; false wakes you for any post in your view, and the watcher here follows that " +
      "stance too. It blocks until a post concerns you, every member is idle, or `timeout` seconds pass. " +
      "While the user has a question you have not answered it returns at once with a reminder instead of " +
      "blocking: answer them first.",
    promptSnippet: "Block until a post concerns you, or the board goes idle.",
    parameters: {
      type: "object",
      properties: {
        swarm_id: { type: "string", description: "Swarm to wait on (see the swarm tool's `list`). Omit for the bound one." },
        since: { type: "number", description: "Wake for posts after this number." },
        mentions_only: { type: "boolean", description: "Wake only for posts naming you (default true)." },
        timeout: { type: "number", description: "Seconds to wait (default: the CLI's, 600)." },
      },
      required: ["since"],
      additionalProperties: false,
    },
    prepareLoadout: oneSurface,
    executionMode: "sequential",
    async execute(_toolCallId, raw, signal) {
      const p = params(raw);
      const reminder = userWaitReminder(awaitingReply);
      if (reminder) return toPi({ ok: true, text: reminder, data: null });
      anyPost = p.mentions_only === false;
      const seconds = number(p.timeout) ?? 600;
      const opts: Opts = { ...asFlag(), since: p.since, timeout: p.timeout, "any-post": p.mentions_only === false };
      return toPi(await board("wait", targetArgs(p), only(opts), seconds * 1000 + 15000, signal));
    },
  });

  pi.registerToolRenderer((name, next) => {
    const inherited = next();
    if (!BOARD_TOOLS.has(name)) return inherited;
    return {
      ...inherited,
      renderResult: (result: Renderable, _options: unknown, theme: Themeish) => {
        const body = lines(result, theme, textOf(result));
        return { render: () => body, invalidate: () => {} };
      },
    };
  });

  pi.registerCommand("swarm", {
    description: "Start an OpenSwarm swarm for this folder and show its board",
    async handler(args, ctx) {
      const task = args.trim();
      if (!task) {
        ctx.ui.notify("usage: /swarm <one line task>", "warning");
        return;
      }
      if (!installed()) {
        ctx.ui.notify(INSTALL_HINT, "error");
        return;
      }
      const created = await call("new-swarm", [], { title: task, folder: ctx.cwd }, NEW_SWARM_TIMEOUT_MS);
      if (!created.data) {
        ctx.ui.notify(created.text, "error");
        return;
      }
      sync(created.data);
      await lead();
      const roster = fields((await board("status", targetArgs())).data);
      const body = [
        `swarm ${boundId || "(unknown)"}`,
        roster.members ? rosterLine({ members: roster.members }) : "(no roster yet)",
        `follow it: ${String(roster.watch || `openswarm watch ${boundId}`).trim()}`,
        `open it: ${String(roster.board || "openswarm board").trim()}`,
      ].join("\n");
      pi.sendMessage({ customType: "openswarm_start", content: body, display: true, details: { swarm: boundId, roster } }, { triggerTurn: false });
      ctx.ui.notify(`swarm ${boundId} started for ${ctx.cwd}`, "info");
    },
  });

  pi.on("session_start", () => {
    void lead();
    startWatch();
  });

  /**
   * Where the board stands, in one line at the start of a turn. An MCP coordinator is told this by
   * `for_you` in every result; this surface ends its turn to answer the user, so without it a
   * coordinator starts a turn not knowing what arrived while it was away.
   */
  pi.on("before_agent_start", (event) => {
    if (event.messageType === "user") awaitingReply = true;
    if (!boundDir) return;
    const head = number(readState(boundDir).head) ?? 0;
    if (!head) return;
    return {
      message: { customType: "openswarm_head", content: headLine(head, delivered), display: false, details: { head, read: delivered } },
    };
  });

  pi.on("message_end", (event) => {
    awaitingReply = replyAwaiting(awaitingReply, event.message as { role?: string; content?: unknown });
  });
  pi.on("session_shutdown", () => {
    stopWatch();
  });

  void lead();
  startWatch();
}
