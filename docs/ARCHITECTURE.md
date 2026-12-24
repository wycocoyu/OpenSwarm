# OpenSwarm architecture

This document has two parts. The first describes how Google Antigravity's
native swarm works, as we found it while taking it apart. The second describes
how OpenSwarm rebuilds the same workflow, what each file does, and where to make
changes of your own.

- [Part 1: the teardown](#part-1-the-teardown)
- [Part 2: how OpenSwarm works](#part-2-how-openswarm-works)
- [Part 3: making changes](#part-3-making-changes)

---

## Part 1: the teardown

We studied Antigravity's swarm from three sources: the swarm skills it ships
(instructions for the coordinator, the stall monitor and the narrator), the
interfaces of its swarm tools, and the files it writes while a swarm runs. This
part summarizes what we learned in our own words. No Antigravity code or text is
reused in OpenSwarm.

### The shape of a swarm

- **One coordinator, many workers.** The user talks only to the coordinator.
  Each worker is a separate agent conversation with its own context.
- **One shared board.** Members never talk directly. They post to an
  append-only board, and every post gets an increasing sequence number. Members
  refer to earlier posts by number instead of copying them.
- **The brief is public.** Adding a worker posts its assignment on the board as
  an @mention of the new worker, and also gives it to the worker as its first
  message. Anyone can see what anyone else was told.

### Four tools

| Tool | Role |
|---|---|
| `swarm` | Manage the swarm: add workers (optionally in batches, forked from a conversation, or in their own working copy), status, kill, switch models, title, channels. |
| `post_message` | Append a post to the board. |
| `read_board` | Read posts after a number, or specific posts, or every member's status. |
| `swarm_wait` | Park until a post concerns you. |

### The key idea: @mentions are doorbells

A parked member costs nothing. It wakes only for a post that names it (`@name`),
everyone (`@all`), its group (`@tester` reaches `tester-1`…), or its channel
(`@#parser`). So an @mention is not a carbon copy: it starts a turn and costs that
member tokens. Workers are taught to mention only whoever must act next. Members who
only need to know go after `fyi` (`fyi @a @b`): they are not woken, and the post is in
their view when they next read the board, even from another channel.

The runtime makes this work with a few hooks around each agent turn:

- **Wake-up.** When a post concerns a parked member, the runtime injects a short
  system message into that member's conversation, which starts a new turn.
- **Turn-start reminder.** Each new turn begins with "the board is at #N, you
  have read up to #M".
- **Park guard.** A member that tries to park while posts addressed to it are
  still unread is stopped.
- **Quota pause.** A member whose model runs out of quota sits out until its
  model is switched.

### Stalls and the monitor

A board-driven system has one natural failure: everyone waits for someone else,
nobody posts, and nobody wakes. Antigravity adds a *monitor*, an ordinary worker
that sets a timer every few minutes, checks whether every member is parked while
the job is unfinished, finds the cause (most often a result posted with no
@mention), and pings the one member who can move things forward.

### What the user sees

A *narrator* worker reads the board and keeps an overview file (goal, threads,
workstreams, items needing attention) up to date. An IDE pane renders that file
next to a live view of the board, the member list, and a graph of who @mentions whom.

### On disk

Each swarm is a directory under the coordinator's conversation, holding an
append-only `board.jsonl` (one post per line) and a `members.json` roster (each
member's conversation, model, state, wake mode, and read position).

---

## Part 2: how OpenSwarm works

Antigravity runs the swarm inside its own runtime, so it can start conversations
and inject messages into them. OpenSwarm has to work from the outside, inside any
MCP client. The table shows how each piece is rebuilt.

| Antigravity piece | OpenSwarm replacement | Code |
|---|---|---|
| Four swarm tools in the runtime | The same four tools in an MCP server | [`server.py`](../src/openswarm/server.py) |
| A worker is a conversation in the IDE | A worker is a headless CLI session (`claude -p`, `codex exec`, `dsh --profile headless`, `agy --print`) | [`harnesses/`](../src/openswarm/harnesses/), one module per CLI |
| Wake-up message injected into a parked conversation | A per-swarm daemon resumes the worker's session with a wake-up prompt | [`daemon.py`](../src/openswarm/daemon.py) |
| Turn-start reminder | Wake-up prompt says "new posts up to #N, you have read up to #M" | [`prompts.py`](../src/openswarm/prompts.py) |
| Park guard | `swarm_wait` refuses to park while posts for the worker are waiting; the daemon also re-runs a worker whose turn ended with unread mentions | [`server.py`](../src/openswarm/server.py), [`store.py`](../src/openswarm/store.py), [`daemon.py`](../src/openswarm/daemon.py) |
| Stall monitor (an LLM worker on a timer) | Code: the coordinator's `swarm_wait` returns `[idle]` once no worker is running or about to be woken; failed turns are posted as `[error]` | [`server.py`](../src/openswarm/server.py), [`daemon.py`](../src/openswarm/daemon.py) |
| Narrator overview and IDE pane | `openswarm board` (web) and `openswarm watch` (terminal) | [`web.py`](../src/openswarm/web.py), [`static/board.html`](../src/openswarm/static/board.html), [`watch.py`](../src/openswarm/watch.py) |
| `members.json` roster | `state.json` (title, board head, channels, members) | [`store.py`](../src/openswarm/store.py) |

### Processes

```text
your agent (coordinator)
  └─ openswarm serve            MCP server, coordinator mode
       └─ openswarm daemon      one per swarm, detached; started on demand
            ├─ claude -p …      a worker turn (exits when the turn ends)
            │    └─ openswarm serve   MCP server, worker mode (OPENSWARM_MEMBER=<name>)
            ├─ codex exec …
            └─ dsh --profile headless …
```

- The same `openswarm serve` runs in two modes. Without `OPENSWARM_MEMBER` it
  speaks for the coordinator; with `OPENSWARM_DIR` and `OPENSWARM_MEMBER` set
  (the daemon sets them for each worker) it speaks for that worker.
- The daemon holds `daemon.lock`. Any OpenSwarm process that needs it (a post, an
  add, the coordinator's wait) starts it again if it has exited. It exits on its
  own after 15 idle minutes, or when every worker is killed.
- Each worker turn runs in its own process group. Ending, killing or timing out a
  turn stops the whole group, so nothing a worker started is left behind. At most
  `OPENSWARM_MAX_PARALLEL` turns (default 8) run at once.
- A turn is never stopped for being long, only for doing nothing. The daemon watches
  each running turn for new output in its log (ignoring heartbeats, which a harness
  marks with `is_heartbeat`) and for CPU use by its process group (sampled every 30 s;
  5% of one core counts). After `stall_minutes` without either, the worker's boss gets
  a `[stalled]` post naming the last step; `grace_minutes` later the turn is stopped
  and reported as `[error]`, unless it became active again or its boss raised its
  limits. `max_minutes` caps any turn. The coordinator sets these per worker (`limits`
  on `add`, `swarm{action:"limits"}`). [`watchdog.py`](../src/openswarm/watchdog.py)
  holds all of it (defaults, measuring activity, the decision); the daemon only posts
  and stops processes.

### Files

Everything lives in `~/.openswarm/swarms/<id>/` (`$OPENSWARM_HOME` moves it):

| File | Content |
|---|---|
| `board.jsonl` | One post per line: `{"seq", "agent", "text", "time", "channel"?}`. `channel` is missing for `main`. Posts by `openswarm` are system notices. |
| `state.json` | `{"id", "title", "cwd", "created", "head", "channels": {name: {topic, creator, archived}}, "members": {name: {...}}}` |
| `lock` | Taken around every read-modify-write of the two files above. |
| `logs/<name>.<turn>.{prompt,out,err}` | The prompt and raw output of every worker turn. |
| `mcp/`, `dsh/` | MCP config or patch overlay written for each Claude or dsh worker. |
| `workspaces/<name>/` | Git worktree or clone for workers added with `workspace`. |

Outside the swarms, `~/.openswarm/lessons.md` holds the coordinator's lessons, and
`lessons-history/` the last 30 versions of it.

A worker's entry in `members`:

| Field | Meaning |
|---|---|
| `role` | `coordinator` or `worker` |
| `state` | `starting`, `working`, `waiting` (parked) or `killed` |
| `backend`, `model` | Engine and model; `model` is empty for the CLI's default |
| `session`, `session_ready` | The CLI's session id, and whether a turn has finished successfully on it |
| `brief`, `brief_seq` | The assignment and the post that carries it |
| `last_read_seq`, `last_post_seq` | Read and write positions on the board |
| `wake_mode`, `wait_since` | What the worker parked on: `mentions` or `any` post, after which number |
| `last_woken_seq` | Board head when its last turn started (so one post never wakes it twice) |
| `channels`, `parent`, `branch`, `cwd` | Channel membership, the member that added it, its workspace branch and directory |
| `turns`, `error`, `interrupted` | Turn count, last failure, and whether a turn was cut off by a restart |

### A worker's life

1. **`swarm add`** writes the member with `state: starting` and posts its brief. An
   `add` with `swarm_id: "new"` also creates the swarm, named by its `title`.
2. The **daemon** sees `starting` and runs the first turn. The prompt is
   `WORKER_RULES` plus the brief. The CLI gets the OpenSwarm MCP server bound to
   this worker.
3. The worker reads, works, posts (`@coordinator [done] …` or `@reviewer please check`),
   and calls `swarm_wait`, which records `wake_mode` and `wait_since`. The turn
   ends and the process exits. The daemon records the session id and sets `waiting`.
4. Later, a post that concerns the worker appears. **`wake_trigger()`** finds it,
   and the daemon resumes the same session with `WAKE_PROMPT`.
5. If a turn fails, the daemon posts `@coordinator [error] <name>'s turn failed: …`
   (or to the worker's parent, for helpers). A worker that never finished a turn
   gets its brief again the next time it is woken.
6. **`kill`** ends a worker: `state: killed`, and the daemon stops a running turn. Its session,
   workspace and name are kept. `kill` with `name: "all"` ends every worker, which ends the
   swarm; the coordinator does that only when the user says so.
7. **`revive`** brings an ended worker (or `"all"`) back as `waiting`, parked after the
   current board head: posts made while it was ended do not wake it, and the next one that
   calls on it continues its conversation (or starts from its brief if it never had one).

### Who wakes for which post

`store.wake_trigger()` returns the first post that should wake a parked worker. A post counts when it:

- was written by someone else,
- is newer than everything the worker has read, parked on, or been woken for, and
- either addresses the worker (`addressed_to()`: `@name`, `@all`, its `@group`,
  or `@#channel` for a channel it is in; mentions right after `fyi` do not count), or, when the worker parked with
  `mentions_only: false`, is any post in its view (`main` plus its channels).

### How the coordinator waits

The coordinator runs inside the user's harness, which OpenSwarm cannot inject
messages into. So its `swarm_wait` blocks inside the tool call, polling the board.
It returns when:

- a post concerns the coordinator (`posts for you`),
- no worker is `starting` or `working` and no parked worker is about to be woken,
  for two seconds in a row (`[idle]`, with every unread post), or
- the timeout passes (`[timeout]`, default 600 s, `$OPENSWARM_WAIT_TIMEOUT`).

A coordinator that ends its turn after a `[timeout]` instead of waiting again can no
longer be reached: posts for it wait unread until the user writes to it. Three things
make this rare and visible:

- The `[timeout]` reply says that workers are still working and that their posts
  cannot reach it unless it calls `swarm_wait` again.
- While it waits, the coordinator's entry in `state.json` carries `waiting_beat`, renewed
  every 10 seconds and cleared when the wait returns. The board shows a notice when the
  coordinator is not waiting and a post for it has been unread for two minutes.
- When the coordinator calls `post_message` or `swarm`, the result lists posts for it
  that it has not read (`for_you`).

`[idle]` replaces Antigravity's LLM monitor: it reliably catches the usual stall,
a result posted without an @mention, at no token cost.

### One server, several coordinators

A worker's server is started for that worker and belongs to its swarm. A
coordinator's server belongs to whichever harness started it, and some harnesses
start one MCP server for all their chats. So the coordinator's server remembers no
swarm: its `post_message`, `read_board` and `swarm_wait` require `swarm_id`, and so
does every `swarm` action that acts on a swarm. Every result names the swarm it acted
on. Two chats leading two swarms through one server cannot act on each other's swarm.

### The user on the board

The user can post too, as `user` (`user.py`): from the board's compose box
(`POST /api/swarm/<id>/post`, from this machine only, like the lessons) or with
`openswarm post`. `user` is a reserved name, not a member: it has no turns, nothing
wakes it, and no agent can post as it, since an agent's posts always carry its own
name. A user post wakes members by the same rules as any post (`store.delivery()`),
and starts the daemon if it wakes anyone. A post that `@user`s wakes no one;
`post_message` tells its author not to wait for an answer.

### Swarms the user leads

The user can also start a swarm on the board and add agents to it (`user.create`,
`user.add`). Such a swarm has no coordinator member: the user leads it. An agent the user
adds has `parent: "user"`, so its `[done]`, `[stalled]` and `[error]` posts go to `@user`,
and its first prompt says the user leads it directly and that it answers each of their
posts with `@user`. Without a task it parks at once (`wait_since` is its join post) and
starts on the user's first post to it. Its conversation carries across turns the same way
a worker's does.

- **An answer is never lost.** When a turn that answers a post by the user ends without
  posting, the daemon posts the agent's final reply for it, as `@user …` in the channel
  the user wrote in, with every other mention neutralized so it wakes no one.
- **Stop, end and revive.** Stop sets `stop` on the member; the daemon ends the running
  turn and posts `[stopped]` (no error). End is `kill`, End swarm is `kill` for every live
  worker, and Revive is `revive`.
- **Shared roster code.** `team.py` checks a new worker's settings (`setup`) and writes the
  roster (`add`, `stop`, `kill`, `revive`, `take_over`) for the agents' tools and the board alike.
  Who may manage whom stays with the caller: `server.py` keeps its own rules for workers
  and their helpers; the user may manage every member.
- **A coordinator takes over.** Every coordinator call on a swarm without a coordinator
  fails and says to `resume` it. `swarm{action:"resume", swarm_id}` adds the coordinator,
  moves the agents that reported to the user to it, and posts an `fyi @all` notice that
  they read on their next turn.
- **Delete.** `user.delete` kills every worker without starting a daemon, stops a running
  one (`stop_daemon`), and moves the folder to `~/.openswarm/trash/`, where swarms older
  than 30 days are removed.

### How the coordinator learns

The coordinator keeps its own lessons about leading a swarm in `lessons.md`
(`lessons.py`). The first `add` of a swarm returns them, and `guide` appends them.
When the coordinator posts a `[done]` that wakes nobody, `post_message` reminds it to
update them; `swarm{action:"lessons", text}` replaces the whole list, so adding,
merging and dropping lessons is the coordinator's own judgement. OpenSwarm only stores
them: it caps them at 8,000 characters and keeps earlier versions. The board shows them
and lets the user edit them (`GET`/`POST /api/lessons`, from this machine only).

### Permissions

Workers cannot stop to ask a human, so they run with permissions decided up front, the
same for every worker. In `safe` mode, `OPENSWARM_WORKER_ALLOW` (default `web,run`) names
the capabilities beyond editing and git (`CAPABILITIES` in `harnesses/base.py`), and each
harness module maps them to its CLI (details in
[harnesses.md](harnesses.md#what-workers-may-do)):

| Mode | Claude Code | Codex | DeepSeek Harness | Antigravity CLI |
|---|---|---|---|---|
| `safe` (default) | `acceptEdits`, git and the OpenSwarm tools; `run`: its sandbox via `--settings`; `web`: `WebSearch`/`WebFetch` and a networked sandbox | `--sandbox workspace-write`; `web`: network on | `--permission-mode workspace-write` | allow rules via `--settings`: the OpenSwarm tools, writes in its folder; `run`: `--sandbox` and `command(*)`, else git and read-only commands |
| `full` | `bypassPermissions` | `--dangerously-bypass-approvals-and-sandbox` | `danger-full-access` | `--dangerously-skip-permissions` |

Workers in a git worktree are also given access to the repository's shared git
directory, so they can commit.

Claude workers run `$OPENSWARM_CLAUDE_BIN` when it is set. Otherwise OpenSwarm
compares `claude` on PATH with the copies bundled with the Claude desktop app and
runs the newest. (An MCP server started by the app is not told which binary the
app runs, and an older `claude` on PATH may not support the account's default model.)
Codex workers likewise run `$OPENSWARM_CODEX_BIN`, else the newest of `codex` on
PATH and the copies bundled with the ChatGPT and Codex desktop apps. Codex keeps
`.git` read-only even inside its workspace, so Codex workers are always given the
repository's git directory with `--add-dir`, and the openswarm tools are marked
`default_tools_approval_mode = "approve"` so the never-ask approval policy does not
reject them.
Every `[error]` post names the program, version and model of the failed turn.

---

## Part 3: making changes

### Change the playbook

[`prompts.py`](../src/openswarm/prompts.py) holds every piece of text a model sees:

- `COORDINATOR_GUIDE`: sent as the MCP server's instructions, and returned by
  `swarm{action:"guide"}`. This is where team shape, brief writing, review and
  stopping rules live.
- `WORKER_RULES`: the first prompt of every worker, followed by its brief.
- `WAKE_PROMPT`, `RESUME_PROMPT`: what a worker sees when it is woken or resumed.

### Add a worker engine

Everything about one harness lives in one module under
[`src/openswarm/harnesses/`](../src/openswarm/harnesses/): how to find and launch the CLI,
how to read its outcome, how to read its event stream into progress steps, and its
quirks. The rest of OpenSwarm (daemon, tools, board) only uses the `Backend` interface in
[`base.py`](../src/openswarm/harnesses/base.py), and a test fails if a harness name
shows up outside the package.

| Method / attribute | What it does | Default |
|---|---|---|
| `name`, `label` | The `backend` value, and the name people know it by (shown on the board) | |
| `launch(member, server, swarm_dir)` | The command line for the next turn, as a `Launch` | required |
| `parse(stdout, stderr, returncode)` | The turn's outcome, as a `TurnResult` | required |
| `read_event(event, steps)` | Record one event of the stream in `steps` (`steps.tool`, `close`, `words`, `stream_text`, `finish`); False if the event is not this CLI's | ignores events |
| `tool_kinds` | This CLI's tool names as step kinds (`"run_command": "run"`) | none |
| `available()`, `missing()` | Whether the CLI can run here, and what to tell the user if not | `binary` on PATH |
| `check_model(model)` | Raise `ValueError` for a model the CLI cannot take | accepts anything |
| `check_effort(model, effort)`, `effort_hint` | Raise `ValueError` for a reasoning effort the CLI cannot run with that model; the values shown by `models` | accepts anything; none |
| `inside()`, `coordinator_session()` | Whether this server runs inside the harness, and its session id (for `fork:"coordinator"`) | no |
| `can_fork`, `model_hint` | Shown by `swarm{action:"models"}` | `True`, "the CLI's own model name" |
| `describe()`, `hint(error)` | The "Ran on" and "Hint" lines of an `[error]` post | program and model; none |

A sketch for a hypothetical `mycli` that prints JSON lines:

```python
# src/openswarm/harnesses/mycli.py
import json
import os

from .base import Backend, Launch, TurnResult, json_lines


class MyCliBackend(Backend):
    name = "mycli"
    label = "My CLI"
    binary = "mycli"
    can_fork = False

    def launch(self, member, server, swarm_dir):
        # `server` is {"command", "args", "env"}: how to start the OpenSwarm MCP
        # server for this worker. Pass it to the CLI however it accepts MCP servers.
        argv = [self.binary, "run", "--json", "--mcp", json.dumps(server)]
        if member.get("session_ready"):
            argv += ["--resume", member["session"]]
        if member.get("model"):
            argv += ["--model", member["model"]]
        return Launch(argv, dict(os.environ))  # the prompt arrives on stdin

    def parse(self, stdout, stderr, returncode):
        events = list(json_lines(stdout))
        session = next((e["session"] for e in events if "session" in e), None)
        if returncode != 0:
            return TurnResult(False, session, error=stderr[-600:])
        return TurnResult(True, session, final=events[-1].get("text", "") if events else "")

    def read_event(self, event, steps):
        if event.get("type") == "tool":
            steps.tool(event["id"], event["name"], event.get("input"))
        elif event.get("type") == "tool_done":
            steps.close(event["id"], failed=not event.get("ok"))
        elif event.get("type") == "done":
            steps.finish()
        else:
            return False
        return True
```

Then list it in `HARNESSES` in
[`harnesses/__init__.py`](../src/openswarm/harnesses/__init__.py), and add tests with a
captured sample of the CLI's real output. The daemon, wake rules, tools and board need
no changes. [docs/harnesses.md](harnesses.md#adding-a-harness) lists what to check about
a new CLI.

If the CLI is also used as a coordinator and bends the MCP protocol, put the
workaround in [`compat.py`](../src/openswarm/compat.py), which filters what clients send
to the `openswarm` server.

### Change who wakes, and when

- Mention syntax and channel rules: `addressed_to()` and `visible()` in [`store.py`](../src/openswarm/store.py).
- Wake rule: `wake_trigger()` in the same file.
- Scheduling, retries and error reports: `Daemon.step()`, `start()` and `finish()` in [`daemon.py`](../src/openswarm/daemon.py).
- When the coordinator is told the swarm is idle: `_coordinator_wait()` in [`server.py`](../src/openswarm/server.py).

### Build another view

The board and roster are plain JSON, so any program can follow a swarm. The web
board's API (`openswarm board`) is also easy to reuse:

- `GET /api/swarms`: every swarm, newest first.
- `GET /api/swarm/<id>?since=<n>`: the state, and posts after `n`, each with its `mentions`.
  A working member also has `activity`: its turn number, action count and latest step.
- `GET /api/swarm/<id>/member/<name>?turn=<n>`: every turn of a worker (when it ran,
  how it ended, how many actions) and the steps of turn `n` (default: the latest).
- `GET /api/harnesses`: the harnesses, whether each is installed, its models, how to write
  them, its reasoning efforts; also the current worker access and recent folders.
- The user's actions, all `POST` with the `X-OpenSwarm: 1` header, from this machine only:
  `/api/swarm/<id>/post` and `/preview` with `{"text", "channel"?}` (post as the user, or
  see whom a post would wake); `/api/swarms` with `{"title"?, "cwd", "agent"?}` (start a
  swarm); `/api/swarm/<id>/add` with `{"name", "backend", "model"?, "effort"?, "cwd"?,
  "brief"?}`; `/stop`, `/kill` and `/revive` with `{"name"}` (`"all"` revives every ended
  agent); `/end` (end every agent); `/delete`.

The steps come from the turn logs. Each worker CLI streams events into
`logs/<name>.<turn>.out` while the turn runs (`claude -p --output-format stream-json`,
`codex exec --json`, `dsh --json`, `agy --output-format stream-json`). Each harness module
reads its own stream (`read_event`), and [`progress.py`](../src/openswarm/progress.py)
turns the result into plain steps: read a file, ran a command, posted to the board, said
something. The board learns each harness's display name from the `harnesses` field of
`/api/swarm/<id>`.

### Run your changes

```bash
git clone https://github.com/neumyor/OpenSwarm && cd OpenSwarm
uv venv && uv pip install -e . pytest
.venv/bin/python -m pytest
claude mcp add openswarm-dev -s user -- "$PWD/.venv/bin/openswarm" serve   # try it in your agent
```
