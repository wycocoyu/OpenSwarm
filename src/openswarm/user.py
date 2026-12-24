"""What the user does from the board or the command line: post, and lead swarms.

The user is not a member: nothing wakes them, and they post as ``user``, a name no
agent can take. Their posts wake members by the same rules as anyone's. A swarm the
user starts has no coordinator; an agent added with no author reports to the user.
:func:`resolve_author` and :func:`resolve_backend` pick what a command-line ``add`` speaks as
and what it runs on.
"""

from __future__ import annotations

import os
from typing import Any

from . import team
from .daemon import ensure_daemon, stop_daemon
from .harnesses import BACKENDS, default_backend
from .store import MAIN, MAX_POST, USER, Swarm, check_channel, delivery

MAX_TEXT = MAX_POST
MAX_TITLE = 120


def preview(swarm: Swarm, text: str) -> dict[str, Any]:
    """Who a post of ``text`` by the user would wake and inform, without posting it."""
    sent = delivery(swarm.read_state(), USER, text)
    return {"wakes": sent["wakes"], "fyi": sent["fyi"], "unknown": sent["unknown"]}


def post(swarm: Swarm, text: str, channel: str = MAIN) -> dict[str, Any]:
    """Post ``text`` as the user and start the daemon, so the members it calls on wake.
    Raises ``ValueError`` for an empty or too long text or a channel no one can post to."""
    text = text.strip()
    if not text:
        raise ValueError("the post is empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"the post is {len(text)} characters; the limit is {MAX_TEXT}")
    target = check_channel(swarm.read_state(), channel or MAIN)
    seq = swarm.post(USER, text, target)
    sent = delivery(swarm.read_state(), USER, text)
    if sent["wakes"]:
        ensure_daemon(swarm)
    return {"seq": seq, "channel": target, "wakes": sent["wakes"], "fyi": sent["fyi"], "unknown": sent["unknown"]}


def _agent(state: dict[str, Any], agent: dict[str, Any]) -> tuple[list[str], team.Setup, str]:
    """Check an agent the user wants to add: its name, what it runs on, its brief."""
    brief = str(agent.get("brief") or "").strip()
    if len(brief) > MAX_TEXT:
        raise ValueError(f"the brief is {len(brief)} characters; the limit is {MAX_TEXT}")
    names = team.names_for(str(agent.get("name") or "").strip().lower())
    how = team.setup(state, str(agent.get("backend") or ""), agent.get("model"), agent.get("effort"), agent.get("cwd"))
    return names, how, brief


def create(title: str, cwd: str, agent: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start a swarm the user leads, in folder ``cwd``, optionally with its first agent
    (``{name, backend, model?, effort?, brief?}``). Nothing is created if a check fails."""
    folder = os.path.abspath(os.path.expanduser(cwd.strip())) if cwd and cwd.strip() else ""
    if not folder or not os.path.isdir(folder):
        raise ValueError(f"the folder {cwd!r} does not exist")
    first = _agent({"cwd": folder}, agent) if agent else None
    title = " ".join(title.split())[:MAX_TITLE]
    if not title and first:
        title = " · ".join(x for x in (first[0][0], first[1].model or BACKENDS[first[1].backend].label) if x)
    swarm = Swarm.create(title or "untitled", folder, coordinator_backend=None)
    workers = team.add(swarm, first[0], [first[2]], first[1], USER, USER) if first else []
    return {"swarm_id": swarm.id, "title": title or "untitled", "workers": workers}


def resolve_author(swarm: Swarm, author: str = "") -> str:
    """Who an ``add`` speaks as: ``author`` when given, which must name a member of the roster or
    the user; with none, the swarm's coordinator if it has one, else the user. A name no one in the
    roster holds raises ``ValueError`` listing what the roster does hold."""
    wanted = author.strip()
    members = swarm.read_state()["members"]
    if not wanted:
        return "coordinator" if "coordinator" in members else USER
    if wanted == USER:
        return USER
    if wanted not in members:
        roster = ", ".join(sorted(members)) or "no one yet"
        raise ValueError(f"--as {wanted!r} is not a member of this swarm; the roster holds {roster}")
    return wanted


def resolve_backend(swarm: Swarm, backend: str = "") -> str:
    """The harness an ``add`` puts a worker on: ``backend`` when given, else the harness the
    swarm's coordinator runs, else :func:`default_backend`. A name handed in stays untouched, so
    an unknown harness is still refused by :func:`team.setup` with the list of real ones."""
    wanted = backend.strip()
    if wanted:
        return wanted
    coordinator = swarm.read_state()["members"].get("coordinator", {})
    return coordinator.get("backend") or default_backend()


def add(swarm: Swarm, agent: dict[str, Any], author: str = USER) -> dict[str, Any]:
    """Add an agent that reports to ``author`` (``{name, backend, model?, effort?, cwd?, brief?}``).
    With a brief it starts on it, posted by ``author``; without one it waits for the first post to
    it. ``author`` defaults to the user, whom nothing wakes: see :func:`resolve_author`."""
    names, how, brief = _agent(swarm.read_state(), agent)
    workers = team.add(swarm, names, [brief], how, author, author)
    return {"workers": workers, "author": author}


def _worker(swarm: Swarm, name: str, ended: bool = False) -> str:
    """``name`` if it is a live agent (with ``ended``: one that was ended)."""
    if name not in team.workers(swarm.read_state(), ended):
        raise LookupError(f"no {'ended ' if ended else ''}agent named {name!r} in this swarm")
    return name


def stop(swarm: Swarm, name: str) -> dict[str, Any]:
    """Stop the agent's running turn; its conversation is kept."""
    return {"stopped": bool(team.stop(swarm, [_worker(swarm, name)]))}


def kill(swarm: Swarm, name: str) -> dict[str, Any]:
    """End the agent; it can be revived with its conversation."""
    return {"ended": [name], "kept_workspaces": team.kill(swarm, [_worker(swarm, name)])}


def end(swarm: Swarm) -> dict[str, Any]:
    """End every agent of the swarm; they can be revived with their conversations."""
    names = team.workers(swarm.read_state())
    if not names:
        raise ValueError("no agent is live in this swarm")
    return {"ended": names, "kept_workspaces": team.kill(swarm, names)}


def revive(swarm: Swarm, name: str) -> dict[str, Any]:
    """Bring back an ended agent (``all``: every ended agent), parked with its conversation."""
    names = team.workers(swarm.read_state(), ended=True) if name == "all" else [_worker(swarm, name, ended=True)]
    if not names:
        raise ValueError("no agent of this swarm was ended")
    return {"revived": names, "fresh": team.revive(swarm, names)}


def delete(swarm: Swarm) -> dict[str, Any]:
    """Remove every agent, stop the daemon if one runs and move the swarm to the trash folder.
    Starting a daemon here would race the move, so none is started."""
    live = [n for n, m in swarm.read_state()["members"].items()
            if m.get("role") == "worker" and m.get("state") != "killed"]
    kept = team.kill(swarm, live, wake=False) if live else []
    if not stop_daemon(swarm):
        raise ValueError("its agents are still stopping; try again in a moment")
    return {"deleted": swarm.id, "trash": str(swarm.trash()), "kept_workspaces": kept}
