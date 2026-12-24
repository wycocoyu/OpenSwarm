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
  cliCommand,
  concerns,
  parseJson,
  readNew,
  renderPost,
  rosterLine,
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

const ACTIONS = ["add", "status", "kill", "stop", "revive", "models", "new-swarm"] as const;
const BOARD_TOOLS = new Set(["swarm", "post_message", "read_board", "swarm_wait"]);

type Flags = Record<string, string | number | boolean>;
type Opt = Record<string, string | number | boolean | undefined>;
type Outcome = { ok: boolean; text: string; data: unknown };
type BoardPost = { seq: number; agent: string; text: string; channel?: string };
type Renderable = { details?: unknown; content?: unknown };
type Themeish = { fg?: (kind: string, text: string) => string };
type BoardArgs = {
  action?: string;
  name?: string;
  brief?: string;
  backend?: string;
  model?: string;
  effort?: string;
  title?: string;
  folder?: string;
  all?: boolean;
  text?: string;
  channel?: string;
  since?: number;
  limit?: number;
  status?: boolean;
  mentions_only?: boolean;
  timeout?: number;
};
type State = {
  id?: string;
  channels?: Record<string, unknown>;
  members?: Record<string, { channels?: unknown; last_read_seq?: unknown }>;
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
function only(opts: Opt): Flags {
  const out: Flags = {};
  for (const [key, value] of Object.entries(opts)) {
    if (value !== undefined && value !== null && value !== "" && value !== false) out[key] = value;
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
  opts: Opt = {},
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

  /** The swarm this session speaks for, so a later swarm cannot be read by accident. */
  function swarmArgs(): string[] {
    return boundId ? [boundId] : [];
  }

  /**
   * Which member a board read speaks for. With `$OPENSWARM_MEMBER` set the CLI already resolves
   * to it, and `--as` just makes the argv match the local counter. Without it, name the member
   * only when this swarm actually has one: `mark_read` skips a name that is not a member, and a
   * swarm the user leads has no coordinator, so posting as one would be refused.
   */
  function asFlag(): Opt {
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
    opts: Opt = {},
    timeoutMs = CALL_TIMEOUT_MS,
    signal: AbortSignal | undefined = undefined,
  ): Promise<Outcome> {
    const outcome = await call(verb, args, opts, timeoutMs, signal);
    sync(outcome.data);
    return outcome;
  }

  /** A post that reached this member starts a turn; nobody has to type to see it. */
  async function tick(): Promise<void> {
    if (ticking || !boundDir) return;
    ticking = true;
    try {
      const fresh = readNew(tail(join(boundDir, "board.jsonl")), delivered);
      if (!fresh.length) return;
      const outcome = await call("read", swarmArgs(), asFlag());
      const reported = fields(outcome.data).messages;
      const list = Array.isArray(reported) ? (reported as BoardPost[]) : fresh;
      const posts = list.slice(0, WAKE_LIMIT);
      const channels = channelsOf();
      // What this session already injected or showed the model is not new, whoever the board
      // thinks is reading: a swarm the user leads has no coordinator, so its cursor stays 0.
      const mine = posts.filter((post) => post.seq > delivered && concerns(member(), post, channels));
      delivered = Math.max(delivered, highest(posts), Array.isArray(reported) ? highest(list) : 0);
      sync(outcome.data);
      if (!mine.length) return;
      // Pi's sendCustomMessage takes deliverAs "nextTurn" before triggerTurn and only queues it
      // (agent-session.js:2050, drained inside _startRun at :1653), so an idle session never
      // starts. followUp starts the run when idle and queues behind the turn when it does not.
      pi.sendMessage(
        { customType: "openswarm_board", content: mine.map(renderPost).join("\n"), display: true, details: { posts: mine } },
        { deliverAs: "followUp", triggerTurn: true },
      );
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
      "Manage the swarm this session is bound to. Actions:\n" +
      "`add`: start a worker (`name`, `brief`, `backend`, `model`, `effort`); the brief is posted to it.\n" +
      "`status`: every member, its state, its wake mode and its board positions.\n" +
      "`kill`: end a member, keeping its conversation for `revive` (`all`: every live one).\n" +
      "`stop`: end a member's current turn only.\n" +
      "`revive`: bring back an ended member (`all`: every ended one).\n" +
      "`models`: the backends and models a worker can run on.\n" +
      "`new-swarm`: start a swarm in a folder (`title`, `folder`) and bind to it.\n" +
      "Not offered here: switching a member's model, changing stall limits, renaming the swarm, " +
      "channels, listing your swarms, the coordinator guide and the cross-swarm lessons " +
      "(issue #25 tracks them). Reach them with the `openswarm` command line instead.",
    promptSnippet: "Add, stop, end, revive or list swarm members; start a new swarm.",
    parameters: {
      type: "object",
      properties: {
        action: { type: "string", enum: [...ACTIONS], description: "What to do." },
        name: { type: "string", description: "Member for add, kill, stop or revive. `all` means every one." },
        brief: { type: "string", description: "For add: what that member owns and what done looks like." },
        backend: { type: "string", description: "For add: which agent CLI runs it. See `models`." },
        model: { type: "string", description: "For add: model id for that backend." },
        effort: { type: "string", description: "For add: reasoning effort." },
        title: { type: "string", description: "For new-swarm: a short name for the job." },
        folder: { type: "string", description: "For new-swarm: folder the swarm works in (default: this session's)." },
        all: { type: "boolean", description: "For kill or revive: every member that fits, not one name." },
      },
      required: ["action"],
      additionalProperties: false,
    },
    prepareLoadout: oneSurface,
    async execute(_toolCallId, raw, signal, _onUpdate, ctx) {
      const p = params(raw);
      const action = p.action || "status";
      const opts: Opt = {};
      let args: string[] = [];
      if (action === "add") {
        if (!boundId) return toPi({ ok: false, text: "swarm add needs a swarm: run action new-swarm first, or set OPENSWARM_DIR", data: null });
        args = [boundId];
        opts.name = p.all ? "all" : p.name;
        opts.brief = p.brief;
        opts.backend = p.backend;
        opts.model = p.model;
        opts.effort = p.effort;
        if (!opts.name) return toPi({ ok: false, text: "swarm add needs `name`: the member to start", data: null });
      } else if (action === "kill" || action === "stop" || action === "revive") {
        args = swarmArgs();
        opts.name = p.all ? "all" : p.name;
        if (!opts.name) return toPi({ ok: false, text: `swarm ${action} needs \`name\`, or all: true`, data: null });
      } else if (action === "new-swarm") {
        if (!p.title) return toPi({ ok: false, text: "swarm new-swarm needs `title`: a short name for the job", data: null });
        opts.title = p.title;
        opts.folder = p.folder || ctx.cwd;
        const made = await board(action, args, opts, NEW_SWARM_TIMEOUT_MS, signal);
        await lead();
        return toPi(made);
      } else if (action === "models") {
        return toPi(await call(action, [], {}, ADD_TIMEOUT_MS, signal));
      } else if (action === "status") {
        args = swarmArgs();
      }
      const timeout = action === "add" ? ADD_TIMEOUT_MS : action === "new-swarm" ? NEW_SWARM_TIMEOUT_MS : CALL_TIMEOUT_MS;
      return toPi(await board(action, args, opts, timeout, signal));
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
      if (!text) return toPi({ ok: false, text: "post_message: the post is empty", data: null });
      const flags = only({ json: true, ...asFlag(), channel: p.channel });
      // boundary: the CLI never inserts --, and a swarm id before -- makes argparse reject the
      // rest, so a post starting with a dash is sent with no id: it lands on the newest swarm.
      const argv = text.startsWith("-")
        ? cliCommand("post", [], only({ json: true, ...asFlag(), channel: p.channel })).concat("--", text)
        : cliCommand("post", swarmArgs().concat(text), flags);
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
      "`status`: instead of posts, every member's state and board positions.",
    promptSnippet: "Read unseen board posts, or the roster with status.",
    parameters: {
      type: "object",
      properties: {
        since: { type: "number", description: "Read posts after this number. Omit for your cursor." },
        limit: { type: "number", description: "Most posts to return." },
        status: { type: "boolean", description: "Show the roster instead of posts." },
      },
      additionalProperties: false,
    },
    prepareLoadout: oneSurface,
    async execute(_toolCallId, raw, signal) {
      const p = params(raw);
      return toPi(await board("read", swarmArgs(), { ...asFlag(), since: p.since, limit: p.limit, status: p.status }, CALL_TIMEOUT_MS, signal));
    },
  });

  pi.registerTool({
    name: "swarm_wait",
    label: "Wait for board",
    description:
      "Wait for the next post that concerns you. Pass the highest post number you have actually read " +
      "as `since`, not the board head. `mentions_only` true (the default) wakes you only for @you, @all " +
      "or @#your-channel; false wakes you for any post in your view. It blocks until a post concerns you, " +
      "every member is idle, or `timeout` seconds pass.",
    promptSnippet: "Block until a post concerns you, or the board goes idle.",
    parameters: {
      type: "object",
      properties: {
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
      const opts: Opt = { since: p.since, timeout: p.timeout, "any-post": p.mentions_only === false };
      const seconds = number(p.timeout) ?? 600;
      return toPi(await board("wait", swarmArgs(), { ...asFlag(), ...opts }, seconds * 1000 + 15000, signal));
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
      const roster = fields((await board("status", swarmArgs())).data);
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
  pi.on("session_shutdown", () => {
    stopWatch();
  });

  void lead();
  startWatch();
}
