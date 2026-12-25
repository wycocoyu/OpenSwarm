"""What a member does from a shell, with no MCP connection.

A worker whose harness cannot load an MCP server (a web ADE, a CI runner, a plain
script) still shares one board with everyone else: the daemon polls the board, so a
post written here wakes the members it names exactly as a tool call does. Identity
comes from the environment the daemon already gives every worker (``OPENSWARM_DIR``,
``OPENSWARM_MEMBER``), so a worker's own commands need no arguments at all.

The verbs are the board tools, in order: ``post``, ``read``, ``wait``, ``status``.
They change nothing else about a swarm: starting agents is the coordinator's or the
user's job (see :mod:`openswarm.user`).
"""

from __future__ import annotations

import os
import shlex
import sys
import time
from typing import Any

from . import watchdog
from .daemon import ensure_daemon
from .harnesses import worker_access
from .store import (LIVE_STATES, MAIN, MAX_POST, USER, Swarm, addressed_to, check_channel, delivery,
                    mark_read, starts_a_turn, visible, wake_trigger)

READ_LIMIT = 200
POLL_SECONDS = 0.25
DEFAULT_TIMEOUT = 600.0


def cli_command(sub: str, swarm: Swarm) -> str:
    """How to run one ``openswarm`` subcommand for this swarm from here."""
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "bin", "openswarm")
    if os.path.isfile(script):
        return f"{shlex.quote(os.path.abspath(script))} {sub} {swarm.id}"
    return f"{shlex.quote(sys.executable)} -m openswarm {sub} {swarm.id}"


def resolve(swarm_arg: str = "", as_arg: str = "") -> tuple[Swarm, str]:
    """The swarm and the member a command speaks for.

    ``swarm_arg``: an id, a unique prefix or a path; with none, the swarm in
    ``$OPENSWARM_DIR``, else the newest one. ``as_arg``: a member name; with none,
    ``$OPENSWARM_MEMBER``, else the user (who is never a member).
    """
    if swarm_arg and swarm_arg.strip():
        swarm = Swarm.find(swarm_arg.strip())
    elif os.environ.get("OPENSWARM_DIR"):
        swarm = Swarm(os.environ["OPENSWARM_DIR"])
    else:
        swarms = Swarm.list_all()
        if not swarms:
            raise LookupError("no swarms yet: start one from your agent, or pass a swarm id")
        swarm = Swarm.find(swarms[0]["id"])
    name = (as_arg or os.environ.get("OPENSWARM_MEMBER") or USER).strip()
    return swarm, name


def view_of(state: dict[str, Any], name: str) -> tuple[list[str], bool]:
    """(channels, sees everything) for ``name``. The user and a coordinator see all."""
    member = state["members"].get(name, {})
    return member.get("channels", []), name in (USER, "coordinator")


def concerns(state: dict[str, Any], name: str, msg: dict[str, Any], mentions_only: bool) -> bool:
    """Does this post concern ``name``? The same rule the board tools use."""
    if msg["agent"] == name:
        return False
    channels, everything = view_of(state, name)
    if addressed_to(name, msg["text"], channels, everything):
        return True
    return not mentions_only and visible(msg, channels, everything)


def head_note(swarm: Swarm, name: str) -> dict[str, int]:
    state = swarm.read_state()
    return {"head": state["head"], "you_have_read": state["members"].get(name, {}).get("last_read_seq", 0)}


def post(swarm: Swarm, name: str, text: str, channel: str = "") -> dict[str, Any]:
    """Post ``text`` as ``name``, and start the daemon so the members it names wake."""
    text = text.strip()
    if not text:
        raise ValueError("the post is empty")
    if len(text) > MAX_POST:
        raise ValueError(f"the post is {len(text)} characters; the limit is {MAX_POST}")
    state = swarm.read_state()
    if name not in state["members"] and name != USER:
        raise LookupError(f"{name!r} is not a member of swarm {swarm.id} (see: openswarm status {swarm.id})")
    home = (state["members"].get(name, {}).get("channels") or [MAIN])[0]
    target = check_channel(state, channel or home)
    seq = swarm.post(name, text, target)
    state = swarm.read_state()
    sent = delivery(state, name, text)
    if starts_a_turn(state, name, text, target, sent["wakes"]):
        ensure_daemon(swarm)
    return {"seq": seq, "channel": target, "as": name, "wakes": sent["wakes"], "fyi": sent["fyi"],
            "unknown": sent["unknown"], **head_note(swarm, name)}


def read(swarm: Swarm, name: str, since: int | None = None, limit: int = READ_LIMIT,
         channel: str = "", status: bool = False, seqs: list[int] | None = None) -> dict[str, Any]:
    """The posts ``name`` has not read; its cursor moves past what it is given. With ``seqs``,
    exactly those posts instead, and the cursor stays where it is."""
    if status:
        return {"status": "ok", **status_payload(swarm)}
    state = swarm.read_state()
    if seqs:
        wanted = {int(s) for s in seqs}
        picked = [m for m in swarm.messages(min(wanted) - 1) if m.get("seq") in wanted]
        return {"messages": picked, **head_note(swarm, name)}
    start = state["members"].get(name, {}).get("last_read_seq", 0) if since is None else max(0, since)
    msgs = swarm.messages(start)
    if channel == "*":
        kept = msgs
    elif channel:
        wanted = channel.lstrip("#").lower()
        kept = [m for m in msgs if m.get("channel", MAIN) == wanted]
    else:
        channels, everything = view_of(state, name)
        kept = [m for m in msgs if visible(m, channels, everything)
                or addressed_to(name, m["text"], channels, everything)
                or addressed_to(name, m["text"], channels, everything, fyi=True)]
    limit = max(1, min(limit, 200))
    page, more = kept[:limit], len(kept) > limit
    if page and not channel:
        mark_read(swarm, name, page[-1]["seq"] if more else max([state["head"]] + [m["seq"] for m in page]))
    out: dict[str, Any] = {"messages": page, **head_note(swarm, name)}
    if more:
        out["more"] = f"{len(kept) - limit} more; read with --since {page[-1]['seq']}"
    return out


def waiting(swarm: Swarm, others: dict[str, dict[str, Any]], since: int) -> list[str]:
    """Members, other than the waiter, that can still put a post on this board."""
    busy = []
    for name, member in others.items():
        if member["state"] in ("starting", "working"):
            busy.append(name)
        elif member["state"] == "waiting" and wake_trigger(name, member, swarm.messages(since)) is not None:
            busy.append(name)
    return busy


def wait(swarm: Swarm, name: str, since: int, mentions_only: bool = True,
         timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Block until a post concerns ``name``, the board goes idle, or time runs out.

    This is ``swarm_wait`` for a shell: the caller is inside its own turn, so it waits
    instead of parking. Pass the highest post number you have actually read.
    """
    since = max(0, since)
    deadline = time.monotonic() + max(1.0, float(timeout))
    while True:
        state = swarm.read_state()
        msgs = swarm.messages(since)
        mine = [m for m in msgs if concerns(state, name, m, mentions_only)]
        if mine:
            page = mine[:READ_LIMIT]
            mark_read(swarm, name, page[-1]["seq"])
            out: dict[str, Any] = {"status": "posts for you", "messages": page, **head_note(swarm, name)}
            if len(mine) > len(page):
                out["more"] = f"{len(mine) - len(page)} more; read with: openswarm read"
            return out
        live = {n: m for n, m in state["members"].items() if n != name and m["state"] in LIVE_STATES}
        if not waiting(swarm, live, since):
            unread = [m for m in msgs if m["agent"] != name]
            return {"status": "[idle]", "note": "nobody is working and nobody will post: the board is yours to act on",
                    "unread": unread[:READ_LIMIT], **head_note(swarm, name)}
        if time.monotonic() >= deadline:
            return {"status": "[timeout]", "note": f"nothing after #{since} within {timeout:g}s; wait again",
                    **head_note(swarm, name)}
        time.sleep(POLL_SECONDS)


def status_payload(swarm: Swarm) -> dict[str, Any]:
    """Every member, its state and its board positions: the rows the ``status`` tool gives."""
    state = swarm.read_state()
    members = []
    for name, m in state["members"].items():
        row: dict[str, Any] = {"name": name, "role": m["role"], "state": m["state"],
                               "last_read_seq": m.get("last_read_seq", 0), "last_post_seq": m.get("last_post_seq", 0)}
        if m.get("last_post_time"):
            row["last_post_time"] = m["last_post_time"]
        if m["role"] == "worker":
            row.update(backend=m["backend"], model=m.get("model") or "(default)",
                       **({"effort": m["effort"]} if m.get("effort") else {}), turns=m.get("turns", 0),
                       wake_mode=m.get("wake_mode", "mentions"), wait_since=m.get("wait_since", 0))
            for key in ("parent", "channels", "branch"):
                if m.get(key):
                    row[key] = m[key]
            if m.get("branch"):
                row["workspace"] = m["cwd"]
            if m.get("error"):
                row["last_error"] = m["error"]
            row["limits"] = watchdog.effective(m)
            if m.get("stalled_since"):
                row["stalled_since"] = m["stalled_since"]
            if m.get("park_wakes"):
                row["park_wakes"] = m["park_wakes"]  # turns the park guard gave it in a row
            if m["state"] == "working" and m.get("turn_started"):
                row["turn_started"] = m["turn_started"]
        members.append(row)
    return {"swarm_id": swarm.id, "title": state["title"], "head": state["head"],
            "worker_access": worker_access(), "watch": cli_command("watch", swarm), "board": cli_command("board", swarm),
            "channels": sorted(state.get("channels", {})), "members": members}
