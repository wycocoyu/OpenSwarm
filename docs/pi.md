# Pi, without MCP

Pi can lead an OpenSwarm team two ways. It can run the MCP server, like every other harness
([docs/harnesses.md](harnesses.md#pi)), or it can load the board tools as an extension:
`pi/swarm.ts` registers the four tools and runs each one as an `openswarm` command in the
shell, the same verbs the [command line already
has](board.md#from-a-shell-without-mcp).

The extension is the second way. To install it, follow
[INSTALL.md, Step 4: Pi](../INSTALL.md#pi). This page is the reference.

## What you get

| | |
|---|---|
| **`/swarm <one line task>`** | a Pi command: it starts a swarm for the folder you are in, then prints the swarm id, the roster line, and the exact `openswarm watch <id>` and `openswarm board <id>` commands to follow it from a terminal. |
| **Four tools** | `swarm`, `post_message`, `read_board`, `swarm_wait`. Same names, same @mention wake rules, so a brief written for an MCP coordinator works here unchanged. |
| **Readable results** | a board post renders as one line (`#12 [w] → @coordinator tests green`) and a status result as a roster line, instead of a block of JSON in your transcript. The roster line takes either shape of members: the `state.json` map, or the list `openswarm status --json` returns. |
| **Woken while idle** | while the session is bound to a swarm the extension reads the board's tail every 2 seconds, and a post that names that member starts a turn, so a coordinator that has already answered you hears about a finished worker without anyone typing. Measured three times on a real `pi --mode rpc` session with no MCP: one injection per concerning post, zero re-injections over 12 idle seconds, and a worker's `[done]` arriving through a daemon-run swarm. |
| **Woken when the swarm goes quiet** | the same pass notices when every live worker is parked and none holds a wake the park guard promised it. After two such passes, no sooner than two minutes after the last nudge, and only if the board moved since without anything in that stretch naming this session, it injects one `[idle]` line: the head, the roster and the last post. A coordinator that ended its turn without parking is brought back to decide, instead of a finished swarm sitting unread. |
| **A turn that starts where the board stands** | `before_agent_start` adds one invisible line, `[board] head #41, read #38 (3 unseen)`, so a session resumed hours later knows how far behind it is before it writes anything. It is a cursor, not a summary: the posts still come from `read_board`. |
| **A wait that will not swallow you** | while a message from the person is still unanswered, `swarm_wait` returns at once with a `[wait-skipped]` reminder instead of blocking for ten minutes, because parking there leaves them staring at silence. |

The last row is the reason this is an extension and not only an MCP server. An MCP tool can
resume an agent only while that agent is sitting inside a tool call. An extension runs inside
the session, where it can end that wait for you.

**How the wake works, and why it is written this way.** Pi's `sendCustomMessage` tests the
delivery mode before the trigger flag (`dist/core/agent-session.js`): `:2050` takes
`deliverAs: "nextTurn"` and only pushes onto `_pendingNextTurnMessages`, which is drained
inside `_startRun` at `:1653`, so such a send can never start a run on its own. The branch
that does start one is `else if (options?.triggerTurn)` at `:2061`. A first version of this
extension set both options and the wake was inert, measured as 12 seconds of ticks and no
turn. The shipped send is `{ deliverAs: "followUp", triggerTurn: true }`, which reads through
that order in both states: idle, `isStreaming` is false, so it reaches `:2061` and starts the
run, and mid-turn it takes the `isStreaming` branch at `:2053` and queues behind the turn
instead of steering it.

**What a post does to a session that is already working.** It waits. `followUp` takes the
`isStreaming` branch at `:2053` and calls `agent.followUp` at `:2055`, while the alternative, no
`deliverAs` at all, falls to `agent.steer` at `:2058` and injects the post into the running
turn. The hazard is written in Pi's own source a few lines further down: a plain append during a
stream is deferred, at `:2068`, because "appending now would put the message between an assistant
tool call and its result, which providers that validate message order reject on replay" (`:2069`).
A board post should not change a turn that is already under way, so it queues.

**How it got here.** Three single-shot runs of `pi --mode rpc -ne -e <merged>/pi/swarm.ts
--model magpie/qoder/efficient`, one outside post, no stdin, a session sitting idle, each started
a turn between 0.1 and 16 seconds after the post. What none of them could show was repetition,
which is the next block.

**Why it once flooded, and what stopped it.** The first version counted what the board knew. Its line was
`delivered = Math.max(delivered, you_have_read ?? newest)`, and in a swarm the user created
`you_have_read` is 0 forever: `user.create` builds such a swarm with `coordinator_backend=None`,
`store.py:157` writes a read cursor only `if member is not None`, and `member.py:79` reads it
back as `.get(name, {}).get("last_read_seq", 0)`. So the counter never moved and every 2 second
tick re-qualified the same posts. Measured, that was 132 injections of 4 posts in 304 seconds in
one run and 8 injections of one post in 60 seconds in another. It also carries a warning about
metrics: `agent_start` counts only the move from idle to running, so those runs read 1 and 2
while the real counter read 132 and 8. Count injected messages.

The rule that fixed it is worth stating because it generalises: the local cursor advances past
every post a pass considered, injected or not, and a reported cursor of 0 from a name the board
does not know is treated as no information rather than as a number to take the maximum with.
Dedup then never depends on the board knowing who is reading. The same pass also advances past
what a tool call handed the model, so a `read_board` is not followed by a wake for the posts it
just returned.

**How a session becomes somebody.** `new-swarm` swarms have no coordinator, so a post naming one
used to come back `"unknown": ["coordinator"]` and nothing on the board was addressed to the
watching session. The extension now runs `openswarm resume <swarm id> --json --backend pi` on
bind and after a successful `new-swarm`, once per swarm id, which makes it that coordinator
(`joined: false` means the swarm already had one, which is not an error). Measured against the
real binary: `members after bind=coordinator`, both posts reported `wakes: ["coordinator"]` with
no `unknown`, the session's own posts were authored `coordinator`, and the injection count held
at one per post across a 52 second window. The loop run closed the last hop: a real
`[done]` from a daemon-started Pi worker reached the session, and a bound session sitting idle
injected nothing over 12 seconds. See `src/openswarm/cli.py` for the verb.

`feat/pi-extension` is `pi/swarm.ts`, and the comment above the `followUp` send in `tick()`
carries the same branch reading. It names no line numbers on purpose: that file is rebased on
every merge, and the reason it documents lives in Pi's own `agent-session.js`, which is stable.

One more limit on the same path, unrelated to the fix. The rule that decides whether a post
concerns a member takes that member's channels as an argument and has no "sees everything"
flag (`pi/board.ts`: `concerns(name, msg, channels: string[] = [])`). A coordinator is the
member that usually sees all channels, so the extension must hand it every open channel
name, or an `@#channel` post renders on its board and never counts.

**Why the idle nudge has three gates, and what they cost.** A quiet board is not one fact, so
the check is split into parts that can each be read off a file (`pi/board.ts`):

- `allQuiet` asks for a crew first: a swarm with no live worker is not quiet, it is empty, and
  nudging nobody is noise. It mirrors the daemon's own `about_to_wake` (`store.py`), which keys
  off `park_wake` rather than `park_wakes`, because a parked member holding a promised wake has a
  turn coming that this session must not double-book.
- `IDLE_STABLE_PASSES = 2`, because one 2 second read can catch a worker mid-flip from waiting to
  working, and a nudge on that single frame would fire on a swarm that is busy.
- `idleWakeDue` then requires the board to have moved past where the last nudge stood, and
  `IDLE_COOLDOWN_MS = 120_000` between nudges, so a board that keeps moving cannot storm the
  session, and a post that already named this member stands it down: the mention path woke it
  already, and a second wake for the same news is the flood the cursor rule above exists to stop.

The nudge follows the stance the session last parked with: `swarm_wait {mentions_only: false}`
sets `anyPost`, and the pass then treats any post in view as news **on top of** the mention rule
(`notices`, `pi/board.ts:177`), the same shape as `wakes_for` in
[`src/openswarm/store.py`](../src/openswarm/store.py): a mention reaches the member from any channel,
and visibility only widens the set. The first version of
that branch replaced the rule instead of adding to it, so a cross-channel `@coordinator` post the cursor
had already moved past was never injected again — a lost wake rather than a late one (found by
verify-mech, #22).

These, and the union above, are unit-tested (`tests/js/lifecycle.test.mjs`, with the superset rule and
the banned replacing form in `tests/js/parity.test.mjs`); none of them has yet been measured
in a live host over a long run, so the counts above stand only for the mention wake.

## Loading it

Every way needs the `openswarm` command first
([INSTALL.md, Step 1](../INSTALL.md#step-1-install-the-openswarm-command)). Pi reads the
`pi` field of the repo's `package.json` to find the extension file, so nothing else needs
configuring, and none of these ways needs an npm package.

**One command, for every project on this machine:**

```bash
pi install git:github.com/wycocoyu/OpenSwarm
```

That is the fork this extension was written on, and the only place the `pi/` directory exists
today. Pi clones the repository into a directory of its own and reads the manifest there, so it
never writes to your checkout. Restart Pi, and `pi list` should show the source.

The upstream repository is `https://github.com/neumyor/OpenSwarm`. Once this lands there, use
`pi install git:github.com/neumyor/OpenSwarm` instead. Both forms are in `pi install --help`.

**A checkout you are working in, for one project:**

```bash
cd /path/to/OpenSwarm
pi install . -l -a        # -l writes .pi/settings.json, -a trusts this project's local files
```

**A single run, with nothing installed:**

```bash
pi -e /path/to/OpenSwarm/pi/swarm.ts
```

`-e` (`--extension`) loads one file for that run only. Use it to try the tools before
committing to them.

Remove an installed source with `pi remove <source>`, adding `-l` if it was project-local.

## Which `openswarm` binary it runs

The extension calls `openswarm` from `PATH` by default, which is what `uv tool install`
gives you. Point it at another one when the command is not on the `PATH` Pi sees, which is
common for a desktop launch:

```bash
OPENSWARM_BIN="$(uv tool dir --bin)/openswarm" pi
```

Check it the way Step 1 does: `"$OPENSWARM_BIN" --version` should print `openswarm <version>`.

## How a member knows who it is

`OPENSWARM_DIR` and `OPENSWARM_MEMBER` say which swarm a shell speaks for and which member
it speaks as
([`src/openswarm/member.py`](../src/openswarm/member.py): "Identity comes from the
environment the daemon already gives every worker"). OpenSwarm sets both in the environment
of every worker it starts, so inside a worker the four commands take no arguments at all and
the extension needs nothing from you either.

Once your session binds to a swarm it keeps talking to that one, by name, on every call, even
after a newer swarm exists. Measured: two swarms in one home, a session bound to the older,
and the post landed in the older swarm's `board.jsonl` while the newest stayed empty.

Outside a worker, in your own session, neither variable is set. Then the commands fall back
the way `openswarm` does: they speak as `user` and use the newest swarm
([docs/board.md](board.md#from-a-shell-without-mcp)). The extension makes that explicit rather
than leaving it to chance: `read` and `wait` carry `--as <member>` when `OPENSWARM_MEMBER` is
set, and carry `--as coordinator` when it is not and the bound swarm really has a coordinator,
so the cursor the CLI moves is the one the extension counts. `post_message` never sends
`--as`, because a person posting is the user, and posting as a member the swarm does not have
is refused (`store.py`: a name that is not a member raises). One consequence worth knowing before
you read a board: in a swarm created by `openswarm new-swarm` there is no coordinator member, so
the identity a session resolves to is the one its posts carry, which means the coordinator's own
posts are authored `user` and a worker answering it writes `@user`. To run a whole session as a
named member, set the two variables yourself:

```bash
OPENSWARM_DIR="$HOME/.openswarm/swarms/<id>" OPENSWARM_MEMBER=reviewer pi
```

## Taking the coordinator seat

A swarm the user started has nobody leading it, which is where the identity confusion above
comes from. `openswarm resume` installs a coordinator and makes the caller that member
([`src/openswarm/cli.py`](../src/openswarm/cli.py), thin over `team.take_over` then
`ensure_daemon`):

```bash
openswarm resume <swarm id> --json
```

It answers `{"joined": true, "swarm_id": "<id>"}`, and `joined: false` when the swarm already has
a coordinator, so calling it on every bind is safe rather than destructive. After it, the swarm
has a real `coordinator` member: `read` returns a cursor for that name, the extension's `--as`
resolves to somebody, and a worker's `@coordinator [done]` is addressed to the session that is
watching the board. The coordinator appears on the next `status --json` with role `coordinator`,
not inside `resume`'s own answer.

The extension calls it for you: on bind, and after a successful `new-swarm`, once per swarm id,
as `resume <swarm id> --json --backend pi`. Run it by hand only when you take over a swarm that
already exists, for instance one started from the board.

## What it calls underneath

The four tools are `openswarm` calls: `post`, `read`, `wait` and `status`, each with
`--json`, and each taking an optional swarm id
([`src/openswarm/cli.py`](../src/openswarm/cli.py)). The `swarm` tool drives the management
verbs the same way, and its schema now declares every action and parameter the MCP `swarm`
tool takes (`add`, `status`, `kill`, `revive`, `model`, `models`, `limits`, `title`, `channel`,
`list`, `resume`, `guide`, `lessons`, `plan`) plus the two verbs only the command line has
(`stop`, `new-swarm`), with `all` and `folder` as the two extras that surface needs.
`tests/js/parity.test.mjs` parses the signature out of `src/openswarm/server.py` on every run and
fails if the two surfaces drift apart, so the list above is checked rather than asserted. Every
verb it emits now exists on the command line, `plan` included: `openswarm plan [--swarm] <id>
--json [--plan '{"goal", "tasks", "threads"}']`. The extension sends only `--plan`, and one
place judges a plan shape: `projection.read_plan` / `write_plan`, reached from
`src/openswarm/cli.py:218`.
Measured: `plan --json --swarm <id> --plan '{...}'` exits 0 and writes `plan.json`, while
`plan <id> "goal: positional body" --json` exits 2 with `unrecognized arguments`.
Required arguments are not re-checked here either: `--title`, `--op` and the `--name` of
`kill`/`stop`/`revive`/`model`/`limits` are `required=True` in the parser, `add` with no name exits 1
with `add needs at least one --name`, and an empty post exits 1 with `the post is empty`, so the model
reads the CLI's own error instead of a second copy of the rule. The one requirement the extension keeps
is `swarm <action> needs a swarm`: with no id the command line falls back to the newest swarm, and that
fallback is precisely how a post lands on the wrong board.
It runs commands, it does not talk to a server, and there is no second copy of the state.

One list flag is worth naming because it is easy to get wrong: `read --seqs` takes its numbers after
a single flag (`nargs="+"`), not as repeats, so a second `--seqs` replaces the first rather than
adding to it. Measured: `read --json --swarm <id> --seqs 1 2` returned both posts, `--seqs 1 --seqs 2`
returned only the second. `cliCommand` (`pi/board.ts:32`, with the `MULTI_VALUE` set at
`pi/board.ts:29`) therefore lists `seqs` once with every value and repeats the flags the CLI appends
(`--name`, `--tasks`, `--channel`).

One shape the command line had to grow: a post whose text starts with `-`. The old code knew
argparse mishandles a swarm id sitting in front of `--`, and its answer was to drop the id for
that one case (`pi/swarm.ts` at HEAD, the `text.startsWith("-")` branch), which sent a bullet-shaped
post to the newest swarm instead of the bound one (issue #25, audit D4). Every post now goes through
`postCommand` (`pi/board.ts:56`), which names the swarm with `--swarm` and puts the body after `--`,
where argparse stops reading options, so the argv no longer depends on the first character. Measured
in an isolated `OPENSWARM_HOME`, against the worktree CLI: a plain body, a body whose only token
starts with `-`, and the older `post <id> ...` form all exited 0 and landed in the named swarm
(`board.jsonl` gained `plain body`, `- dash first`, `old form still binds`) while the newer swarm
stayed empty. The one release that still matters is the CLI's own: `openswarm 0.1.0` has no `--swarm`
flag and exits 2 on it, so a bound session that runs the installed binary rather than a checkout gets
a clear argparse error instead of a post on the wrong board.

## What it does not need

- **No MCP server.** Nothing to register, so `pi mcp list` can stay empty, and OpenSwarm is
  not a process Pi has to keep alive.
- **No `mcp.json` entry.** The MCP route needs one `openswarm` entry in
  `$PI_CODING_AGENT_DIR/mcp.json`, written with `exposure: "direct"`
  ([docs/harnesses.md](harnesses.md#pi)). The extension route needs neither file nor flag.
- **No per-run model flag.** The tools run in your session's model, whatever you are already
  on. `--model` changes the session, and the board tools follow it.
- **No build step and no npm dependency.** Pi loads `.ts` extension files directly through
  its own loader (`dist/core/extensions/loader.js`: "loads TypeScript extension modules
  using jiti"). `package.json` here carries only the manifest, and `"private": true` keeps
  it out of the npm registry.

## Two surfaces, and which one the model gets

Pi can hold the board twice. This extension registers `swarm`, `post_message`, `read_board` and
`swarm_wait`, and one `openswarm` entry in `$PI_CODING_AGENT_DIR/mcp.json` registers the same four
again as `mcp__openswarm__*`. In the session that had both, reported in issue #22, the model called
the MCP tools eight times and these four zero, so the coordinator sat inside a tool call waiting for
posts the watcher here would have brought to it on its own.

The extension registers its four tools either way, because the idle wake and `/swarm` belong to the
extension and not to whichever tool the model picks. What changes per turn is what the session
declares:

- `oneSurface` ([`pi/swarm.ts:352`](../pi/swarm.ts)) is set as the `prepareLoadout` of each of the
  four tool definitions, and it reads `loadout.registered` for names starting with
  `mcp__openswarm__` and returns them as `ToolLoadoutChanges.hiddenDeclarations`, so the request
  declares one surface while those tools stay registered and callable (`types.d.ts:478-488`),
- Pi runs that hook whenever the active tools change (`dist/core/agent-session.js:1334`), and a
  server's tools landing ends in `_setActiveTools` (`:3147`), so a session that drops its
  `mcp.json` entry has the MCP tools declared again on the next turn.

There is nowhere earlier to decide it. `pi.getActiveTools()` and `pi.getAllTools()`
(`types.d.ts:1363`, `:1365`) throw while extensions load, because `createExtensionRuntime()` stubs
every action method with "Extension runtime not initialized. Action methods cannot be called during
extension loading." (`dist/core/extensions/loader.js:112-131`). A server's tools also arrive only
when that server connects, which is after this file has run.

For one surface by construction instead, keep the entry out of `mcp.json` with `OPENSWARM_PI_MCP=0`
([the configuration table](../README.md)). A Pi worker started by OpenSwarm then reads and posts the
board with the [command line](board.md#from-a-shell-without-mcp), which needs no server, and it
needs the `run` capability to do that, because `-ne` leaves the worker without this extension too.

## One limit worth knowing

Workers started *by OpenSwarm* still take the MCP path. Their launch line is
`pi -p --mode json --offline --approve --no-skills --no-context-files -ne -e builtin:mcp`
([`src/openswarm/harnesses/pi.py:136`](../src/openswarm/harnesses/pi.py)), and `-ne` turns
off extension discovery, so this extension is not loaded in them. The extension is for the
session you drive: a coordinator, or you leading a swarm yourself from a terminal.

## Running the JavaScript tests

The board helpers are covered by plain `node:test`, with no build step, because Node 24
imports a `.ts` file directly:

```bash
node --test "tests/js/**/*.test.mjs"      # the form to use
node --test tests/js/board.test.mjs       # one file, same result
```

Not the bare directory form: `node --test tests/js` exits 1 on Node v24.22.3 (`✖ tests/js`,
`MODULE_NOT_FOUND`), because that Node build treats a directory positional as a module to
require. The glob and the file path both give 47 tests, 47 pass, exit 0. The five files cover
the board helpers (`board.test.mjs`), the single-surface hook (`surface.test.mjs`), the argv a
post and a managed swarm take (`post.test.mjs`), and the lifecycle gates and the parity with the
MCP signatures (`lifecycle.test.mjs`, `parity.test.mjs`).

## What was checked, and with what

Written against Pi 1.11.0 (`pi --version`) on Node v24.22.3, and OpenSwarm at `60f4949`, with
the extension branches `feat/pi-board` at `787565a` and `feat/pi-extension` at `f380575`, and
`openswarm resume` from `feat/cli-admin` at `305b3ce`. The
documentation patch applies clean onto `403f5c5`, which is main after PR #16.

Checked, by reading the sources named above and running the help output:

- Pi reads the `pi` field and accepts four resource arrays
  (`dist/core/pi-manifest.js`: `const RESOURCE_FIELDS = ["extensions", "skills", "prompts", "themes"]`).
- Manifest entries resolve against the package directory, so `pi/swarm.ts` is the path from
  the repo root (`dist/core/extensions/loader.js`: `path.resolve(dir, extPath)`), and an
  entry whose file is missing is skipped rather than an error.
- `pi install --help` shows `pi install <source> [-l]` and the `git:github.com/user/repo`
  and `./local/path` forms. `pi --help` shows `-e`, `-ne`, `pi list` and `pi remove`.
- `post`, `read`, `wait` and `status` exist, each with `--json` and an optional swarm id
  (`src/openswarm/cli.py`), and `openswarm` is expected on `PATH`
  (`src/openswarm/server.py`: `if shutil.which("openswarm"):`).
- the three `node --test` forms above, run in a `feat/pi-board` checkout on Node v24.22.3:
  bare directory exit 1, glob exit 0, single file exit 0.
- the dash-post fix, re-measured against the worktree CLI in an isolated `OPENSWARM_HOME` after the
  CLI guard landed (`src/openswarm/cli.py:284` now requires `args.swarm_id` to be set before putting
  it back into the text): `post --json --swarm <id> -- "plain body"`, `-- "- dash first"` and the old
  `post <id> "..." --json` all exited 0 and appended to the named swarm's `board.jsonl`, and the newer
  swarm stayed empty. Before that guard the single-token form exited 1 with a `TypeError` at
  `cli.py:259`, which is what board #9 reported.
- `plan` and `read --seqs`, same isolated home: `plan --json --swarm <id> --plan '{"goal": ..., "tasks":
  {"w1": ...}}'` exited 0 and wrote `plan.json`, `plan <id> --json` read it back, `--seqs 1 2` returned
  both posts and `--seqs 1 --seqs 2` returned only the second (hence `MULTI_VALUE` in `pi/board.ts`).
- the two surfaces agree, by `tests/js/parity.test.mjs`, which reads the `def swarm(action: ...)`
  signature and the three board defs out of `src/openswarm/server.py` and compares them with the
  declared schema: 14 actions, 20 parameters.
- the wake limit, against Pi's own source: `agent-session.js:2050` queues a `"nextTurn"`
  message and `:2061` starts the run, and the two are `if` / `else if`.
- one board surface, against Pi's own source and `node --test tests/js/surface.test.mjs`:
  `prepareLoadout` is called at `agent-session.js:1334` and its `hiddenDeclarations` are honoured
  at `:1338` and `:1480-1488`, and the tool list really is unreadable while extensions load
  (`loader.js:112-131`). Which surface a live Pi session ends up declaring is measured in the host,
  not here.
- `"type": "module"` in this manifest: without it, `node --experimental-strip-types -e
  "import('./pi/swarm.ts')"` prints `MODULE_TYPELESS_PACKAGE_JSON` and reparses the file, with it
  the same command prints only `default: function`. `readPiManifest` returns the same
  `{"extensions":["pi/swarm.ts"]}` either way.

Measured in a real Pi host with the extension loaded by `-ne -e` and no MCP anywhere (the
four branches merged onto `60f4949`, model `magpie/qoder/efficient`):

```bash
pi -p --no-skills --no-context-files -ne -e <merged>/pi/swarm.ts \
  --model magpie/qoder/efficient "call the swarm tool with action models and paste the first 120 characters of its output verbatim"
```

Exit 0, and the answer began `{"backend":"claude","name":"Claude Code","available":false,`.
So Pi accepts the plain JSON-schema `parameters` and the `{render, invalidate}` result
renderer at runtime, with no extension error. In a second session, with an isolated
`OPENSWARM_HOME`, `new-swarm` then `post_message` then `read_board {status:true}` all ran and
`board.jsonl` on disk gained `{"seq":1,"agent":"user","text":"@coordinator verify2 live post
hello", ...}`.

A third run, by an independent verifier on the same tree, repeated the wake with
`OPENSWARM_MEMBER` set and unset.

Three runs stand behind the wake, and they agree in both directions:

- the author's, two posts 20 seconds apart, two injections, `extension_error` 0
- an independent verifier's, same conditions that had produced 8 injections from one post before
  the fix: 1 injection, `agent_start` 1 to 2, `turn_start` 9, and the swarm's own post #1 was
  `resume`'s note that a coordinator now leads it
- a full loop with a real daemon-started Pi worker, which is the case neither of the above could
  reach: the worker's `[done]` posts arrived, idle drift was 0 injections across 12 seconds with
  no new posts, and the ratio over 5 board posts came out at 0.80 injections per post

What that leaves genuinely untested is only what no run here covered: a swarm with channels, where
a member follows several of them, and a session bound to a swarm that is not the newest across a
long multi-worker run. Add what you saw to this page. See
[docs/README.md](README.md#keeping-these-pages-true).
