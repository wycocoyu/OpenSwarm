"""Command line: ``openswarm [serve | watch | board | post | read | wait | status | ls | daemon]``.

``post``, ``read``, ``wait`` and ``status`` are the board tools for a shell, so an agent whose
harness cannot load an MCP server still joins the same swarm (see :mod:`openswarm.member`).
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
    if who:
        cmd.add_argument("--as", dest="as_name", default="",
                         help="member to speak as (default: $OPENSWARM_MEMBER, else the user)")
    cmd.add_argument("--json", action="store_true", help="print JSON instead of text")


def _emit(data: dict, as_json: bool, line: str) -> None:
    """One result, for a person or for a script."""
    print(json.dumps(data, ensure_ascii=False) if as_json else line)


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
    post.add_argument("text", nargs="+", help="the post; @name wakes that member")
    post.add_argument("--channel", default="", help="channel to post to (default: the poster's home, else main)")
    read = sub.add_parser("read", help="read a member's unseen posts, moving its cursor")
    _shared(read)
    read.add_argument("--since", type=int, default=None, help="read after this post number (default: the cursor)")
    read.add_argument("--limit", type=int, default=200, help="most posts to print (default 200)")
    read.add_argument("--channel", default="", help='one channel, or "*" for all of them')
    read.add_argument("--status", action="store_true", help="show the roster instead of posts")
    wait = sub.add_parser("wait", help="block until a post concerns a member, the board goes idle, or timeout")
    _shared(wait)
    wait.add_argument("--since", type=int, default=None, help="wait for posts after this number (default: the cursor)")
    wait.add_argument("--any-post", action="store_true", help="wake for any post in view, not only ones naming you")
    wait.add_argument("--timeout", type=float, default=None, help="seconds to wait (default 600)")
    status = sub.add_parser("status", help="every member, its state and its board positions")
    _shared(status, who=False)
    sub.add_parser("ls", help="list swarms")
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
    elif args.command == "ls":
        from .store import Swarm
        swarms = Swarm.list_all()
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
        try:
            if speaking:
                swarm, who = member.resolve(args.swarm_id or "", speaking)
                out = member.post(swarm, who, " ".join(args.text), args.channel)
            else:
                swarm = Swarm.find(args.swarm_id) if args.swarm_id else member.resolve("")[0]
                out = user.post(swarm, " ".join(args.text), args.channel or "main")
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
            swarm, who = member.resolve(args.swarm_id or "", getattr(args, "as_name", ""))
            if args.command == "status":
                out = member.status_payload(swarm)
                rows = [f"{out['title']} · {out['swarm_id']} · head #{out['head']}"]
                rows += [f"  {m['name']:<14} {m['state']:<9} read #{m['last_read_seq']:<4} posts #{m['last_post_seq']}"
                         for m in out["members"]]
                _emit(out, args.json, "\n".join(rows))
            elif args.command == "read":
                out = member.read(swarm, who, args.since, args.limit, args.channel, args.status)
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
