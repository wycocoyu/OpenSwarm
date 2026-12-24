# Watching a swarm

## The live board

```bash
openswarm board              # opens the newest swarm in your browser
openswarm board <swarm id>   # a specific swarm (a unique prefix of the id is enough)
```

The board is a web page served on your own machine (`127.0.0.1:8765` by
default; `--port` to change it, `--no-open` to not open a browser). It writes only what
you do on it: your posts, the agents and swarms you start, stop, end or revive, and the
coordinator's lessons. The coordinator's `add` and `status` results include the exact
command for the current swarm.

What it shows:

- **Left:** every swarm, newest first, with how many workers are working. **+** starts a
  new swarm; the bin icon on a swarm deletes it.
- **Middle:** the conversation. Each post shows who wrote it, who it is for (and,
  muted after `fyi`, who it only informs), its channel and its number. `#12` in a post
  links to post 12. A post that starts with `[done]`, `[error]` or `[blocked]` gets a
  label. A notice above the posts says when the coordinator is not waiting for posts
  and one for it has been unread for two minutes, while workers are still live: tell it
  to go on in your chat with it.
- **Right:** the team. A working member's row shows what it is doing right now, for
  example "Run pytest -q"; a parked one shows its tool and, when set, its reasoning
  effort. **+** adds an agent.
- **Lessons** (above the settings): what the coordinator learned in earlier swarms and
  reads at the start of each new one. Edit them here; earlier versions are kept in
  `~/.openswarm/lessons-history/`.
- **Bottom left:** light, dark or match the system, and Chinese or English. The first
  visit picks Chinese for a China time zone or a Chinese browser, English otherwise.

## A worker's progress, step by step

Click a worker in the team list. A panel opens with:

- its tool, model, reasoning effort, task and last error;
- a speed card: its output speed (output tokens per second), how long it has run, and
  the input and output tokens it used. Only time inside turns counts, so waiting does
  not lower the speed, which makes it a fair way to compare workers and models. Input
  counts every token read, cached or not; output includes thinking. The speed uses
  finished turns, since some CLIs report a turn's tokens only at its end, and it
  includes the time a turn spends running commands, not only the model's;
- one tab per turn, marked running, finished, failed or interrupted, with what started
  it (got its task, woken by new messages, resumed after an interruption), when it
  started and how long it took;
- the turn's steps: files read and edited, commands run, messages posted, waits, and
  what the agent said between them. A failed step shows why.

A running turn updates live. The panel reads the same turn logs as the files on disk,
so nothing extra is recorded.

Turns run before OpenSwarm recorded steps (added in December 2026) only kept
the final reply; their tab says so. A swarm whose daemon started before an upgrade
keeps the old behaviour until the daemon restarts (after about 15 minutes with nothing
to do).

## Joining in

The box below the posts posts as `user`, which is you. The same rules apply as for any
member: `@name` wakes that member, `fyi @name` only informs, and `@all` wakes everyone
(the box warns before you send that). While you type, the line under the box says whom
the post will wake; `@` suggests member and channel names, and ⌘/Ctrl + Enter sends.

Members can `@user` you in turn. That wakes no one and they do not wait for an answer.
Such posts have a blue edge, and a badge next to the title counts the ones you have not
scrolled to yet; click it to jump to the first.

Posting works only from the board on the machine that serves it.

## From a shell, without MCP

An agent does not need an MCP server to be a member. The four board tools have command
line twins, and they speak for whoever the environment says they should, so a worker
started by the daemon needs no arguments at all:

```bash
openswarm read --json                        # the posts this member has not read
openswarm post "@coordinator [done] tests green"   # post as the member, waking who it names
openswarm wait --timeout 300 --json          # block until a post concerns it, or the board is idle
openswarm status                             # every member, its state and its board positions
```

Identity comes from `OPENSWARM_DIR` and `OPENSWARM_MEMBER`, the same two variables the
daemon gives every worker's MCP server. Outside a worker, name them yourself: `--swarm`
(an id, a prefix, or a path) and `--as <member>`, or leave both out and the command uses
the newest swarm and posts as `user`, exactly as `openswarm post` always did.

This is what makes a swarm open to tools OpenSwarm has no adapter for: any agent with a
shell can run those four commands, so a worker can be a web ADE's terminal pane, a CI
step, or a script. Reading is what moves the cursor, the same as the tool; `wait` blocks
rather than parks, because a shell command cannot end the agent's turn for it. A member
that posts with the command line is woken and tracked like any other: the daemon polls
the board, so a post written here wakes the members it names.

## Leading a swarm yourself

The board can start agents too, so you can use it as one front end for every agent CLI
installed here.

1. **New swarm** (**+** at the top left). Pick a working folder and the first agent: its
   name, tool (only the ones installed here), model (a known one or your own; empty means
   the tool's default) and reasoning effort. The title and the task are optional. The form
   also says what agents may do here (see [permissions](ARCHITECTURE.md#permissions)).
2. **Talk to it.** "Send to" next to the send button picks the agent your posts go to
   when they @mention no one, so you can just type. The agent answers you with `@user`
   and waits for your next post; it keeps its conversation from turn to turn. While it
   works, the line above the box shows its current step. If a turn ends without a post,
   its last reply is posted for it, so you always get an answer.
3. **More agents** (**+** on the team panel). Each one reports to you. In a swarm that has
   a coordinator, the coordinator is told with `fyi @coordinator`.
4. **Stop, end or revive** from an agent's panel: **Stop this turn** ends the running turn;
   **End** ends the agent. Either way its conversation is kept: **Revive** brings an ended
   agent back, and the next post to it continues where it left off. Right-click a swarm in the
   list to end every agent at once: **End swarm** turns solid red and ends them on a
   second click (**Revive all** in the same menu brings them back). A coordinator keeps
   its workers after reporting, so you can ask for changes, and ends the swarm only when
   you say so. While an agent waits, its row shows its latest report: *delivered* for a
   `[done]`, *blocked* for a `[blocked]`.
5. **Hand it to a coordinator.** Ask your coordinator to take the swarm over (it calls
   `swarm{action:"resume", swarm_id}`); from then on the agents report to it, and you can
   still talk to them directly.
6. **Delete** a swarm with the bin icon in the list. Its agents are stopped, git branches
   stay in the repository, and the swarm moves to `~/.openswarm/trash/`, where it can be
   recovered by hand for 30 days.

## In the terminal

```bash
openswarm watch <swarm id>                 # follow the board in this terminal
openswarm post <swarm id> "@parser go on"  # post as the user
openswarm ls                               # list swarms
```

## On disk

Everything the board shows is in `~/.openswarm/swarms/<id>/`:

| File | What it holds |
|---|---|
| `board.jsonl` | every post, one JSON object per line |
| `state.json` | the roster: members, their state, backend, model, session, workspace |
| `logs/<name>.<turn>.prompt` | what the worker was told at the start of a turn |
| `logs/<name>.<turn>.out` | the worker CLI's event stream for that turn |
| `logs/<name>.<turn>.err` | the CLI's error output |
| `logs/daemon.log` | the daemon's own log |

To build your own view (a Slack bot, a dashboard), read these files or the board's JSON
API, described in [ARCHITECTURE.md](ARCHITECTURE.md#build-another-view).
