"""What the user does from the board or the command line: post, and lead swarms.

The user is not a member: nothing wakes them, and they post as ``user``, a name no
agent can take. Their posts wake members by the same rules as anyone's. A swarm the
user starts has no coordinator; an agent added with no author reports to the user.
:func:`resolve_author` and :func:`resolve_backend` pick what a command-line ``add`` speaks as
and what it runs on.

The rest are the same management actions the agents' ``swarm`` tool offers, without its
session checks: whoever runs this is the boss of the swarm, and :func:`targets` picks whom a
verb acts on.
"""

from __future__ import annotations

import os
import re
from typing import Any

from . import lessons, projection, prompts, team, watchdog
from .daemon import ensure_daemon, stop_daemon
from .harnesses import BACKENDS, default_backend
from .store import (
    MAIN,
    MAX_POST,
    NAME_RE,
    USER,
    Swarm,
    check_channel,
    delivery,
    starts_a_turn,
)

MAX_TEXT = MAX_POST
MAX_TITLE = 120
CHANNEL_OPS = ("list", "create", "archive", "subscribe", "unsubscribe")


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
    state = swarm.read_state()
    sent = delivery(state, USER, text)
    if starts_a_turn(state, USER, text, target, sent["wakes"]):
        ensure_daemon(swarm)
    return {"seq": seq, "channel": target, "wakes": sent["wakes"], "fyi": sent["fyi"], "unknown": sent["unknown"]}


def fork_source(state: dict[str, Any], source: str) -> tuple[str, str]:
    """(session id, backend) to start a worker inside ``source``'s conversation instead of cold:
    ``coordinator`` (the session this command runs in) or a worker whose first turn has finished."""
    if source == "coordinator":
        session_id = os.environ.get("OPENSWARM_COORDINATOR_SESSION")
        backend = os.environ.get("OPENSWARM_COORDINATOR_BACKEND")
        if not session_id:  # ask the harness this command runs inside
            for be in BACKENDS.values():
                if be.coordinator_session():
                    session_id, backend = be.coordinator_session(), backend or be.name
                    break
        if not session_id:
            raise ValueError("cannot see the coordinator's session id here; set OPENSWARM_COORDINATOR_SESSION "
                             "in this process's env, or fork from a worker")
        return session_id, backend or default_backend()
    member = (state.get("members") or {}).get(source)
    if not member or member.get("role") != "worker":
        raise ValueError(f"no member named {source!r} to fork from")
    if not member.get("session_ready") or not member.get("session"):
        raise ValueError(f"{source} has no conversation yet (its first turn has not finished)")
    return member["session"], member["backend"]


def _agent(state: dict[str, Any], agent: dict[str, Any]) -> tuple[list[str], team.Setup, list[str]]:
    """Check an agent the user wants to add: the names it gives (one, or a group from ``tasks``
    or ``n``), what it runs on, and the brief each of them starts with."""
    brief = str(agent.get("brief") or "").strip()
    if len(brief) > MAX_TEXT:
        raise ValueError(f"the brief is {len(brief)} characters; the limit is {MAX_TEXT}")
    tasks = [str(t).strip() for t in (agent.get("tasks") or []) if str(t).strip()]
    count = len(tasks) if tasks else int(agent.get("n") or 0)
    backend = str(agent.get("backend") or "")
    fork_session = ""
    source = str(agent.get("fork") or "").strip().lower()
    if source:
        fork_session, forked = fork_source(state, source)
        if backend and backend != forked:
            raise ValueError(f"a fork runs on its source's backend ({forked})")
        backend = forked
    how = team.setup(state, backend, agent.get("model"), agent.get("effort"), agent.get("cwd"),
                     agent.get("channels"), agent.get("workspace"), watchdog.clean(agent.get("limits")),
                     fork_session)
    names = team.names_for(str(agent.get("name") or "").strip().lower(), count)
    briefs = [brief + (f"\n\nYour slice: {tasks[i]}" if tasks else "") for i in range(len(names))]
    return names, how, briefs


def create(title: str, cwd: str, agent: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start a swarm the user leads, in folder ``cwd``, optionally with its first agent
    (``{name, backend, model?, effort?, brief?}``). Nothing is created if a check fails."""
    folder = os.path.abspath(os.path.expanduser(cwd.strip())) if cwd and cwd.strip() else ""
    if not folder or not os.path.isdir(folder):
        raise ValueError(f"the folder {cwd!r} does not exist")
    first = _agent({"cwd": folder, "members": {}, "channels": {}}, agent) if agent else None
    title = " ".join(title.split())[:MAX_TITLE]
    if not title and first:
        title = " · ".join(x for x in (first[0][0], first[1].model or BACKENDS[first[1].backend].label) if x)
    swarm = Swarm.create(title or "untitled", folder, coordinator_backend=None)
    workers = team.add(swarm, first[0], first[2], first[1], USER, USER) if first else []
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
    """Add an agent that reports to ``author``: ``{name, backend, model?, effort?, cwd?, brief?,
    tasks?, n?, fork?, workspace?, channels?, limits?}``. With a brief it starts on it, posted by
    ``author``; without one it waits for the first post to it. ``author`` defaults to the user,
    whom nothing wakes: see :func:`resolve_author`."""
    names, how, briefs = _agent(swarm.read_state(), agent)
    workers = team.add(swarm, names, briefs, how, author, author)
    return {"workers": workers, "author": author}


def targets(state: dict[str, Any], name: str) -> list[str]:
    """The workers a management verb acts on: one name, a ``name-N`` group, or ``all``. The
    coordinator is never one of them: it runs in the host's own harness, not in a worker session."""
    wanted = (name or "").strip().lower()
    if not wanted:
        raise ValueError("name is required (see: openswarm status)")
    if wanted == "all":
        found = team.workers(state)
        if not found:
            raise ValueError("no worker is live in this swarm")
        return found
    members = state["members"]
    found = [k for k in members if members[k].get("role") == "worker"
             and (k == wanted or re.fullmatch(rf"{re.escape(wanted)}-\d+", k))]
    if not found:
        raise ValueError(f"no worker named {name!r} in this swarm (see: openswarm status)")
    return found


def set_model(swarm: Swarm, name: str, model: str = "", effort: str | None = None) -> dict[str, Any]:
    """Switch workers' model and/or reasoning effort from their next turn; their conversations are
    kept. ``effort=None`` leaves it as it is, ``effort=""`` returns it to the CLI's own default."""
    if not model and effort is None:
        raise ValueError("model needs --model and/or --effort (see the models verb)")
    with swarm.edit() as state:
        names = targets(state, name)
        for k in names:
            member = state["members"][k]
            be = BACKENDS.get(member["backend"])
            new_model = model or member.get("model", "")
            new_effort = member.get("effort", "") if effort is None else effort.strip().lower()
            if be is not None:
                if model:
                    be.check_model(new_model)
                if new_effort:
                    be.check_effort(new_model, new_effort)
            member["model"], member["effort"] = new_model, new_effort
        first = state["members"][names[0]]
        out = {"status": "switched", "names": names, "model": first["model"], "effort": first["effort"],
               "note": "applies from each worker's next turn; its conversation is kept"}
    ensure_daemon(swarm)
    return out


def set_limits(swarm: Swarm, name: str, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Show, or set, when a worker's turn counts as stuck: ``{stall_minutes, grace_minutes,
    max_minutes}``. A change applies at once, also to a running turn, so the daemon is started."""
    new = watchdog.clean(raw)
    with swarm.edit() as state:
        names = targets(state, name)
        for k in names:
            if new:
                state["members"][k].setdefault("limits", {}).update(new)
        rows = {k: watchdog.effective(state["members"][k]) for k in names}
    ensure_daemon(swarm)
    return {"status": "set" if new else "current", "names": names, "limits": rows,
            "note": "a turn is never stopped for being long, only for doing nothing"}


def rename(swarm: Swarm, title: str) -> dict[str, Any]:
    """Rename the swarm: what an ``add`` with a title does, on its own."""
    title = " ".join(title.split())[:MAX_TITLE]
    if not title:
        raise ValueError("title needs a title")
    with swarm.edit() as state:
        state["title"] = title
    return {"status": "titled", "title": title}


def channels(swarm: Swarm) -> list[dict[str, Any]]:
    """Every channel with its topic, creator, archived flag and live subscribers, ``main`` first."""
    state = swarm.read_state()
    rows = [{"channel": c, "topic": info.get("topic", ""), "creator": info.get("creator"),
             "archived": info.get("archived", False),
             "subscribers": sorted(k for k, m in state["members"].items()
                                   if c in m.get("channels", []) and m["state"] != "killed")}
            for c, info in state.get("channels", {}).items()]
    return [{"channel": MAIN, "topic": "everyone"}] + rows


def channel(swarm: Swarm, op: str, name: str = "", channel: str = "", topic: str = "") -> dict[str, Any]:
    """List, create, archive or (un)subscribe workers to a channel: the same table that decides
    whose view a ``@#channel`` post reaches. ``name`` takes a worker, a group or ``all``."""
    if op not in CHANNEL_OPS:
        raise ValueError(f"op must be one of {', '.join(CHANNEL_OPS)}")
    if op == "list":
        return {"channels": channels(swarm)}
    chan = (channel or "").lstrip("#").lower()
    if not NAME_RE.match(chan) or chan == MAIN:
        raise ValueError("channel must be a lowercase name other than main")
    names = targets(swarm.read_state(), name) if op in ("subscribe", "unsubscribe") else []
    with swarm.edit() as state:
        table = state.setdefault("channels", {})
        if op == "create":
            if chan in table:
                raise ValueError(f"#{chan} exists")
            table[chan] = {"topic": topic.strip(), "creator": USER, "archived": False}
            return {"status": "created", "channel": chan}
        if chan not in table:
            raise ValueError(f"no channel #{chan}")
        if op == "archive":
            table[chan]["archived"] = True
            return {"status": "archived", "channel": chan,
                    "note": f"no more posts; its history stays readable with read --channel {chan}"}
        if op == "subscribe" and table[chan].get("archived"):
            raise ValueError(f"#{chan} is archived")
        for k in names:
            subs = state["members"][k].setdefault("channels", [])
            if op == "subscribe" and chan not in subs:
                subs.append(chan)
            elif op == "unsubscribe" and chan in subs:
                subs.remove(chan)
    return {"status": op + "d", "channel": chan, "names": names,
            "note": "sees new posts from now on; read --channel for the history"}


def plan(swarm: Swarm, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """The plan the board shows: what is saved, or ``raw`` checked and saved in its place. Reading,
    checking and the warnings stay in :mod:`openswarm.projection`, which the MCP ``plan`` action
    calls the same way, so a host cannot save a plan the board would then refuse to show."""
    if raw is None:
        members = swarm.read_state().get("members") or {}
        saved, warn = projection.read_plan(swarm, members)
        return {"plan": saved, "warnings": warn,
                "note": "pass --plan to write it: the goal, one task per worker, the threads"}
    return projection.write_plan(swarm, raw)


def guide() -> dict[str, Any]:
    """The coordinator guide, with what the earlier swarms taught appended when there are lessons."""
    text = lessons.read().strip()
    return {"guide": prompts.COORDINATOR_GUIDE
            + (f"\n## Your lessons from earlier swarms\n\n{text}\n" if text else "")}


def read_lessons() -> dict[str, Any]:
    """What the earlier swarms taught, and the file it lives in."""
    text = lessons.read().strip()
    return {"lessons": text, "characters": len(text), "path": str(lessons.path())}


def write_lessons(text: str) -> dict[str, Any]:
    """Replace the lessons with ``text``; the version it replaces is kept in the history folder."""
    saved = lessons.write(text)
    return {"status": "saved", "characters": len(saved), "path": str(lessons.path()),
            "note": "earlier versions are kept in " + str(lessons.history())}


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
