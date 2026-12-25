"""Command line: ``openswarm [serve | watch | board | post | read | wait | status | add | kill |
stop | revive | model | models | limits | title | channel | plan | ls | guide | lessons | new-swarm | resume
| daemon]``.

``post``, ``read``, ``wait`` and ``status`` are the board tools for a shell, so an agent whose
harness cannot load an MCP server still joins the same swarm (see :mod:`openswarm.member`).

``add``, ``kill``, ``stop``, ``revive``, ``model``, ``models``, ``limits``, ``title``, ``channel``,
``ls``, ``plan``, ``guide``, ``lessons``, ``new-swarm`` and ``resume`` are the management verbs a host needs
to drive a whole swarm from a shell, thin over :mod:`openswarm.user` (``resume`` over
:func:`openswarm.team.take_over`, mirroring the MCP ``resume`` action). Each takes the swarm as an
argument or as ``--swarm``; a host that must never guess which swarm it means passes ``--swarm``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__


def _shared(cmd: argparse.ArgumentParser, who: bool = True) -> None:
    """The arguments every board command takes: which swarm, who is speaking, which output."""
    cmd.add_argument("swarm_id", nargs="?",
                     help="swarm id or prefix (default: $OPENSWARM_DIR, else the newest swarm)")
    cmd.add_argument("--swarm", default="",
                     help="the swarm, named instead of given as the first argument (never both)")
    if who:
        cmd.add_argument("--as", dest="as_name", default="",
                         help="member to speak as (default: $OPENSWARM_MEMBER, else the user)")
    cmd.add_argument("--json", action="store_true", help="print JSON instead of text")


def _emit(data: dict, as_json: bool, line: str) -> None:
    """One result, for a person or for a script."""
    print(json.dumps(data, ensure_ascii=False) if as_json else line)


def _swarm_id(args: argparse.Namespace, text_like: bool = False) -> str:
    """The swarm the command points at: ``--swarm`` or the argument, never two different ones.

    A command ending in free text (``post``) sets ``text_like``: a word the ``--`` separator left
    in the argument slot is part of that text, and ``--swarm`` alone decides where it goes.
    """
    named = (getattr(args, "swarm", "") or "").strip()
    positional = (getattr(args, "swarm_id", "") or "").strip()
    if named and positional and named != positional and not text_like:
        sys.exit(f"--swarm {named!r} is not the swarm argument {positional!r}")
    return named or positional


def _find(swarm_id: str):
    """The swarm a verb acts on: the one it names, else the one this shell belongs to."""
    from . import member
    from .store import Swarm
    try:
        return Swarm.find(swarm_id) if swarm_id else member.resolve("")[0]
    except (LookupError, ValueError) as exc:
        sys.exit(str(exc))


def _manage(args: argparse.Namespace, run, line) -> None:
    """One management verb: hand the swarm to a :mod:`openswarm.user` function, print its answer."""
    try:
        out = run(_find(_swarm_id(args)))
    except (LookupError, ValueError) as exc:
        sys.exit(str(exc))
    _emit(out, args.json, line(out))


def _limits_json(raw: str) -> dict:
    """A ``--limits`` argument: a JSON object like ``{"stall_minutes": 30}`` (checked by the watchdog)."""
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        sys.exit(f'--limits must be a JSON object like {{"stall_minutes": 30}}, got {raw!r}')


def _channel_line(out: dict) -> str:
    """A channel verb, in words: the answer to ``list``, or what happened to one channel."""
    if "channels" in out:
        rows = [f"#{c['channel']}" + (f"  {c['topic']}" if c.get("topic") else "")
                + ("  (archived)" if c.get("archived") else "")
                + (f"  with {', '.join(c['subscribers'])}" if c.get("subscribers") else "")
                for c in out["channels"]]
        return "\n".join(rows)
    return f"{out['status']} #{out['channel']}"


def _plan_json(raw: str) -> dict:
    """A ``--plan`` argument: the whole plan as a JSON object (checked by the projection)."""
    try:
        return json.loads(raw)
    except ValueError:
        sys.exit(f'--plan must be a JSON object like {{"goal": "...", "tasks": {{...}}}}, got {raw[:40]!r}')


def _plan_line(out: dict) -> str:
    """A plan, in words: what is saved, or what was just saved. The warnings come along either way."""
    if "plan" in out:
        if not out["plan"]:
            return "no plan yet (openswarm plan --swarm ID --plan '{...}')"
        saved = out["plan"]
        row = f"{len(saved.get('tasks') or {})} tasks, {len(saved.get('threads') or [])} threads"
    else:
        row = f"{out['status']}: {out['tasks']} tasks" + (f", {out['threads']} threads" if out["threads"] else "")
    return row + ("\n" + "\n".join(out["warnings"]) if out["warnings"] else "")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="openswarm",
        description="Run a swarm of coding agents that work in parallel and talk on a shared board. "
                    "Without a command, serves the MCP server on stdio.")
    parser.add_argument("--version", action="version", version=f"openswarm {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the MCP server on stdio (what your agent harness launches)")
    watch = sub.add_parser("watch", help="follow a swarm's board in this terminal")
    watch.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    watch.add_argument("--history", type=int, default=20, help="earlier posts to show first")
    board = sub.add_parser("board", help="open the live board in your browser")
    board.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    board.add_argument("--host", default="127.0.0.1")
    board.add_argument("--port", type=int, default=8765)
    board.add_argument("--no-open", action="store_true", help="do not open a browser")
    post = sub.add_parser("post", help="post to a swarm's board, as a member or as the user")
    _shared(post)
    post.add_argument("text", nargs="+",
                      help="the post; @name wakes that member (-- before text starting with a dash)")
    post.add_argument("--channel", default="", help="channel to post to (default: the poster's home, else main)")
    read = sub.add_parser("read", help="read a member's unseen posts, moving its cursor")
    _shared(read)
    read.add_argument("--since", type=int, default=None, help="read after this post number (default: the cursor)")
    read.add_argument("--limit", type=int, default=200, help="most posts to print (default 200)")
    read.add_argument("--channel", default="", help='one channel, or "*" for all of them')
    read.add_argument("--seqs", type=int, nargs="+", default=None,
                      help="exactly these post numbers, leaving the read cursor where it is")
    read.add_argument("--status", action="store_true", help="show the roster instead of posts")
    wait = sub.add_parser("wait", help="block until a post concerns a member, the board goes idle, or timeout")
    _shared(wait)
    wait.add_argument("--since", type=int, default=None, help="wait for posts after this number (default: the cursor)")
    wait.add_argument("--any-post", action="store_true", help="wake for any post in view, not only ones naming you")
    wait.add_argument("--timeout", type=float, default=None, help="seconds to wait (default 600)")
    status = sub.add_parser("status", help="every member, its state and its board positions")
    _shared(status, who=False)
    add = sub.add_parser("add", help="add a worker to a swarm, or --new to start one the user leads")
    add.add_argument("swarm_id", nargs="?",
                     help="swarm id or prefix (default: $OPENSWARM_DIR, else the newest swarm)")
    add.add_argument("--swarm", default="",
                     help="the swarm, named instead of given as the first argument (never both)")
    add.add_argument("--new", action="store_true", help="start a new swarm the user leads (needs --title)")
    add.add_argument("--title", default="", help="the new swarm's title (with --new)")
    add.add_argument("--name", action="append", default=[], help="worker name (repeat to add several)")
    add.add_argument("--backend", default="", help="harness the worker runs on (default: the harness the"
                          " swarm's coordinator runs, else $OPENSWARM_BACKEND)")
    add.add_argument("--model", default="", help="model for the worker (see the models verb)")
    add.add_argument("--effort", default="", help="reasoning effort for the worker")
    add.add_argument("--cwd", default="", help="folder the worker works in (the new swarm's folder with --new)")
    add.add_argument("--workspace", default="", help='"inherit" (default, the shared checkout), "worktree"'
                     " (alias share) or \"clone\" (alias branch) for authors who edit while others do")
    add.add_argument("--fork", default="", help='start from that member\'s conversation instead of cold'
                     " (its name, or coordinator)")
    add.add_argument("--channel", dest="channels", action="append", default=[],
                     help="put the worker in this channel (repeat for several; create it first)")
    add.add_argument("--tasks", action="append", default=[],
                     help="one slice per worker, naming them name-1..name-K around the shared --brief")
    add.add_argument("-n", "--n", type=int, default=0, metavar="K",
                     help="add K copies named name-1..name-K (with one --name, instead of --tasks)")
    add.add_argument("--limits", default="", help='when its turn counts as stuck, as JSON, e.g.'
                     ' {"stall_minutes": 30} (see the limits verb)')
    add.add_argument("--brief", default="",
                     help="what the worker starts on; without it it waits for a post that calls on it")
    add.add_argument("--as", dest="as_name", default="",
                     help="member the brief is posted as, and who the worker reports to "
                          "(default: the swarm's coordinator if it has one, else the user)")
    add.add_argument("--json", action="store_true", help="print JSON instead of text")
    kill = sub.add_parser("kill", help="end an agent (revivable); --name all ends every live one")
    kill.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    kill.add_argument("--name", required=True, help="the agent to end, or 'all'")
    kill.add_argument("--json", action="store_true", help="print JSON instead of text")
    stop = sub.add_parser("stop", help="stop an agent's running turn, keeping its conversation")
    stop.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    stop.add_argument("--name", required=True, help="the agent whose turn to stop")
    stop.add_argument("--json", action="store_true", help="print JSON instead of text")
    revive = sub.add_parser("revive", help="bring an ended agent back, parked (--name all: every ended one)")
    revive.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    revive.add_argument("--name", required=True, help="the agent to bring back, or 'all'")
    revive.add_argument("--json", action="store_true", help="print JSON instead of text")
    models = sub.add_parser("models", help="list the harnesses and the models each can take")
    models.add_argument("--json", action="store_true", help="print JSON instead of text")
    model = sub.add_parser("model", help="switch a worker's model and/or effort from its next turn")
    _shared(model, who=False)
    model.add_argument("--name", required=True, help="the worker to switch, a name-N group, or all")
    model.add_argument("--model", default="", help="the model to switch to (see the models verb)")
    model.add_argument("--effort", default=None,
                       help="the reasoning effort to switch to ('': back to the CLI's own default)")
    limits = sub.add_parser("limits", help="show or set when a worker's turn counts as stuck")
    _shared(limits, who=False)
    limits.add_argument("--name", required=True, help="the worker, a name-N group, or all")
    limits.add_argument("--limits", default="", help='the minutes to set, as JSON, e.g. {"stall_minutes": 30}'
                       " (without it: show what applies now)")
    title = sub.add_parser("title", help="rename a swarm")
    _shared(title, who=False)
    title.add_argument("--title", required=True, help="the swarm's new name")
    chan = sub.add_parser("channel", help="list, create, archive or (un)subscribe a channel")
    _shared(chan, who=False)
    chan.add_argument("--op", required=True, help="list, create, archive, subscribe or unsubscribe")
    chan.add_argument("--channel", default="", help="the channel name, with or without the #")
    chan.add_argument("--topic", default="", help="what the channel is for (with --op create)")
    chan.add_argument("--name", default="", help="the worker to (un)subscribe, a name-N group, or all")
    plan = sub.add_parser("plan", help="read the plan the board shows, or write one")
    _shared(plan, who=False)
    plan.add_argument("--plan", default="",
                      help='the whole plan as JSON: {"goal", "tasks", "threads"} (omit to read the plan'
                           " on disk; the same check the MCP plan action runs)")
    guide = sub.add_parser("guide", help="print the coordinator guide, with the saved lessons")
    guide.add_argument("--json", action="store_true", help="print JSON instead of text")
    lessons = sub.add_parser("lessons", help="read the lessons from earlier swarms, or replace them")
    lessons.add_argument("text", nargs="*",
                         help="the whole new text, as one argument or several words (omit to read them)")
    lessons.add_argument("--json", action="store_true", help="print JSON instead of text")
    new_swarm = sub.add_parser("new-swarm", help="start a swarm the user leads, with no coordinator")
    new_swarm.add_argument("--title", required=True, help="a short name for the job")
    new_swarm.add_argument("--folder", required=True, help="the folder the swarm works in")
    new_swarm.add_argument("--json", action="store_true", help="print JSON instead of text")
    resume = sub.add_parser("resume", help="lead a swarm the user started: install a coordinator (MCP resume)")
    resume.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    resume.add_argument("--backend", default="", help="what the coordinator runs on (default: the host's backend)")
    resume.add_argument("--json", action="store_true", help="print JSON instead of text")
    listing = sub.add_parser("ls", aliases=["list"], help="list swarms, newest first")
    listing.add_argument("--json", action="store_true", help="print JSON instead of text")
    daemon = sub.add_parser("daemon", help=argparse.SUPPRESS)
    daemon.add_argument("swarm_dir")
    args = parser.parse_args(argv)

    if args.command in (None, "serve"):
        from .server import main as serve
        serve()
    elif args.command == "daemon":
        from .daemon import main as run_daemon
        run_daemon(args.swarm_dir)
    elif args.command == "board":
        from .web import serve as serve_board
        serve_board(args.host, args.port, args.swarm_id, not args.no_open)
    elif args.command in ("ls", "list"):
        from .store import Swarm
        swarms = Swarm.list_all()
        if args.json:
            _emit({"swarms": swarms}, True, "")
        else:
            if not swarms:
                print("no swarms yet")
            for s in swarms:
                live = ", ".join(s["live_workers"]) or "-"
                print(f"{s['id']}  {s['title']!r}  posts={s['head']}  live={live}")
    elif args.command == "watch":
        from .store import Swarm
        from .watch import watch as run_watch
        try:
            if args.swarm_id:
                swarm = Swarm.find(args.swarm_id)
            else:
                swarms = Swarm.list_all()
                if not swarms:
                    sys.exit("no swarms yet")
                swarm = Swarm.find(swarms[0]["id"])
        except LookupError as exc:
            sys.exit(str(exc))
        try:
            run_watch(swarm, args.history)
        except KeyboardInterrupt:  # the person stopped watching; the swarm goes on
            pass
    elif args.command == "post":
        from . import member, user
        from .store import USER, Swarm
        speaking = args.as_name or os.environ.get("OPENSWARM_MEMBER")
        wanted = _swarm_id(args, text_like=True)
        left = args.swarm_id if wanted and args.swarm_id and args.swarm_id != wanted else ""
        text = " ".join(([left] if left else []) + args.text)
        if left:
            # A word naming another swarm reads like a mistargeted post, but quoting a swarm id in the
            # body is a normal thing to write, so say where it went and post it anyway (never refuse).
            try:
                Swarm.find(left)
            except LookupError:
                pass
            else:
                print(f"warning: {left!r} is a swarm and --swarm already named one; it stays in the "
                      f"text and the post goes to {wanted}", file=sys.stderr)
        try:
            if speaking:
                swarm, who = member.resolve(wanted, speaking)
                out = member.post(swarm, who, text, args.channel)
            else:
                swarm = Swarm.find(wanted) if wanted else member.resolve("")[0]
                out = user.post(swarm, text, args.channel or "main")
        except (LookupError, ValueError) as exc:
            sys.exit(str(exc))
        who = out.get("as") or USER
        line = (f"posted #{out['seq']} to #{out['channel']}{' as ' + who if who != USER else ''}; "
                f"wakes: {', '.join(out['wakes']) or 'nobody'}")
        if out["fyi"]:
            line += f"; informs: {', '.join(out['fyi'])}"
        _emit(out, args.json, line)
        if out["unknown"]:
            print(f"warning: nobody live matches {', '.join('@' + n for n in out['unknown'])}", file=sys.stderr)
    elif args.command in ("read", "wait", "status"):
        from . import member
        try:
            swarm, who = member.resolve(_swarm_id(args), getattr(args, "as_name", ""))
            if args.command == "status":
                out = member.status_payload(swarm)
                rows = [f"{out['title']} · {out['swarm_id']} · head #{out['head']}"]
                rows += [f"  {m['name']:<14} {m['state']:<9} read #{m['last_read_seq']:<4} posts #{m['last_post_seq']}"
                         for m in out["members"]]
                _emit(out, args.json, "\n".join(rows))
            elif args.command == "read":
                out = member.read(swarm, who, args.since, args.limit, args.channel, args.status, args.seqs)
                rows = [f"#{m['seq']} [{m['agent']}] {m['text'][:200]}" for m in out.get("messages") or []]
                if args.status:
                    _emit(out, args.json, json.dumps(out, ensure_ascii=False))
                else:
                    rows = rows or ["(nothing new)"]
                    rows.append(f"head #{out['head']}, you have read #{out['you_have_read']}")
                    if out.get("more"):
                        rows.append(out["more"])
                    _emit(out, args.json, "\n".join(rows))
            else:
                since = args.since if args.since is not None else member.head_note(swarm, who)["you_have_read"]
                out = member.wait(swarm, who, since, mentions_only=not args.any_post,
                                  timeout=args.timeout or member.DEFAULT_TIMEOUT)
                rows = [out["status"]]
                rows += [f"#{m['seq']} [{m['agent']}] {m['text'][:200]}"
                         for m in out.get("messages") or out.get("unread") or []]
                if out.get("note"):
                    rows.append(out["note"])
                _emit(out, args.json, "\n".join(rows))
        except (LookupError, ValueError) as exc:
            sys.exit(str(exc))
    elif args.command == "add":
        from . import user
        from .store import Swarm, USER
        names = [n.strip() for n in args.name if n and n.strip()]
        if not names:
            sys.exit("add needs at least one --name")
        if (args.tasks or args.n) and len(names) > 1:
            sys.exit("add with --tasks or -n takes one --name: the base name of the group")
        wanted = _swarm_id(args)
        if args.new:
            if not args.title.strip():
                sys.exit("add --new needs --title: a short name for the new swarm")
            try:
                made = user.create(args.title, args.cwd or os.getcwd())
                swarm = Swarm.find(made["swarm_id"])
            except (LookupError, ValueError) as exc:
                sys.exit(str(exc))
        elif wanted.strip():
            swarm = _find(wanted)
        else:
            sys.exit("add needs a swarm id, or --new with --title")
        try:
            author = user.resolve_author(swarm, args.as_name)
            backend = args.backend if args.fork else user.resolve_backend(swarm, args.backend)
        except (LookupError, ValueError) as exc:
            sys.exit(str(exc))
        added = []
        for worker in names:
            agent = {"name": worker, "backend": backend, "model": args.model, "effort": args.effort,
                     "brief": args.brief, "workspace": args.workspace, "fork": args.fork,
                     "channels": args.channels, "tasks": args.tasks, "n": args.n,
                     "limits": _limits_json(args.limits)}
            if not args.new and args.cwd:
                agent["cwd"] = args.cwd
            try:
                added += user.add(swarm, agent, author)["workers"]
            except (LookupError, ValueError) as exc:
                sys.exit(str(exc))
        who = "" if author == USER else f" as {author}"
        _emit({"workers": added, "author": author, "swarm_id": swarm.id, "title": swarm.read_state()["title"]},
              args.json, f"added {', '.join(w['name'] for w in added)} to {swarm.id}{who}")
    elif args.command in ("kill", "stop", "revive"):
        from . import user
        name = args.name.strip()
        if not name:
            sys.exit(f"{args.command} needs --name")
        swarm = _find(_swarm_id(args))
        try:
            if args.command == "kill":
                out = user.end(swarm) if name == "all" else user.kill(swarm, name)
                line = f"ended {', '.join(out['ended'])}"
            elif args.command == "revive":
                out = user.revive(swarm, name)
                line = f"revived {', '.join(out['revived'])}"
            else:
                out = user.stop(swarm, name)
                line = f"stopped {name}" if out["stopped"] else f"{name} had no turn running"
        except (LookupError, ValueError) as exc:
            sys.exit(str(exc))
        _emit(out, args.json, line)
    elif args.command == "models":
        from .harnesses import catalog
        rows = catalog()
        if args.json:
            print(json.dumps(rows, ensure_ascii=False))
        else:
            for row in rows:
                listed = ", ".join(row.get("models") or []) or row.get("models_note") or "-"
                absent = "" if row["available"] else " (not installed)"
                print(f"{row['backend']:<8} {row['name']}{absent}  models: {listed}")
    elif args.command == "resume":
        from . import team
        from .daemon import ensure_daemon
        from .harnesses import default_backend
        try:
            swarm = _find(_swarm_id(args))
            joined = team.take_over(swarm, args.backend or default_backend())
            ensure_daemon(swarm)
        except (LookupError, ValueError) as exc:
            sys.exit(str(exc))
        _emit({"joined": joined, "swarm_id": swarm.id}, args.json,
              f"{swarm.id} " + ("is yours to lead" if joined else "already has a coordinator"))
    elif args.command == "model":
        from . import user
        _manage(args, lambda swarm: user.set_model(swarm, args.name, args.model, args.effort),
                lambda out: f"{', '.join(out['names'])} -> {out['model'] or '(CLI default)'}"
                            + (f", effort {out['effort']}" if out["effort"] else ""))
    elif args.command == "limits":
        from . import user
        _manage(args, lambda swarm: user.set_limits(swarm, args.name, _limits_json(args.limits)),
                lambda out: "\n".join(f"{name}: " + " ".join(f"{key.removesuffix('_minutes')}"
                                                             f"={value}" for key, value in row.items())
                                      for name, row in out["limits"].items()))
    elif args.command == "title":
        from . import user
        _manage(args, lambda swarm: user.rename(swarm, args.title), lambda out: f"renamed to {out['title']!r}")
    elif args.command == "channel":
        from . import user
        _manage(args, lambda swarm: user.channel(swarm, args.op, args.name, args.channel, args.topic),
                _channel_line)
    elif args.command == "plan":
        from . import user
        _manage(args, lambda swarm: user.plan(swarm, _plan_json(args.plan) if args.plan else None),
                _plan_line)
    elif args.command == "guide":
        from . import user
        out = user.guide()
        _emit(out, args.json, out["guide"])
    elif args.command == "lessons":
        from . import user
        wanted = " ".join(args.text)
        try:
            if wanted.strip():
                out = user.write_lessons(wanted)
                line = f"saved {out['characters']} characters to {out['path']}"
            else:
                out = user.read_lessons()
                line = out["lessons"] or f"no lessons yet ({out['path']})"
        except ValueError as exc:
            sys.exit(str(exc))
        _emit(out, args.json, line)
    elif args.command == "new-swarm":
        from . import user
        try:
            out = user.create(args.title, args.folder)
        except (LookupError, ValueError) as exc:
            sys.exit(str(exc))
        _emit(out, args.json, f"created {out['swarm_id']} \u00b7 {out['title']} (you lead it)")
