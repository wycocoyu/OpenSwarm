"""The OpenSwarm MCP server.

The same server runs in two modes:

- coordinator (default): started by the user's harness; creates a swarm on
  the first ``swarm add`` and owns it.
- worker: started by a worker's harness with ``OPENSWARM_DIR`` and
  ``OPENSWARM_MEMBER`` set; speaks for that member of that swarm.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import time
from typing import Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP

from . import compat, lessons, projection, prompts, team, watchdog
from .harnesses import BACKENDS, catalog, default_backend, worker_access
from .daemon import ensure_daemon
from .store import (LIVE_STATES, MAIN, NAME_RE, WAIT_BEAT, Swarm, about_to_wake, addressed_to, channel_of,
                    check_channel, delivery, mark_read, unread_for_coordinator, visible, wake_trigger)

WAIT_POLL = 0.5
IDLE_CONFIRM_SECONDS = 2.0
READ_LIMIT = 50


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1)


def _lessons() -> dict[str, Any]:
    """What the coordinator learned in earlier swarms, for the start of a new one."""
    text = lessons.read().strip()
    if not text:
        return {"lessons": "(none yet)", "lessons_note": "Record what this swarm teaches you with "
                "swarm{action:'lessons', text} when it ends or when the user corrects you."}
    return {"lessons": text, "lessons_note": "What you learned in earlier swarms. Weigh them with your "
            "own judgement; what the user says now comes first."}


def _cli(sub: str, swarm: Swarm) -> str:
    """The command a user can paste into a terminal to run ``openswarm <sub>``."""
    if shutil.which("openswarm"):
        return f"openswarm {sub} {swarm.id}"
    script = sys.argv[0] if sys.argv and os.path.basename(sys.argv[0]) == "openswarm" else ""
    if script and os.path.isfile(script):
        return f"{shlex.quote(os.path.abspath(script))} {sub} {swarm.id}"
    return f"{shlex.quote(sys.executable)} -m openswarm {sub} {swarm.id}"


class Session:
    """Who this server speaks for.

    A worker's server belongs to the worker's swarm. A coordinator's server remembers no
    swarm: one server can serve several conversations at once (some harnesses start one
    MCP server for all their chats), so every coordinator call names its swarm."""

    def __init__(self) -> None:
        self.member = os.environ.get("OPENSWARM_MEMBER") or "coordinator"
        self.is_worker = bool(os.environ.get("OPENSWARM_MEMBER"))
        self.swarm: Swarm | None = Swarm(os.environ["OPENSWARM_DIR"]) if os.environ.get("OPENSWARM_DIR") else None

    def require(self) -> Swarm:
        if self.swarm is None:
            raise ValueError("this worker is not in a swarm")
        return self.swarm

    def find(self, swarm_id: str | None, joining: bool = False) -> Swarm:
        """The swarm a coordinator call names. A swarm the user started on the board has no
        coordinator until one takes it over (``joining``: the ``resume`` action)."""
        if not swarm_id or not str(swarm_id).strip():
            raise ValueError("pass swarm_id: the id of the swarm you lead (from add or list). Start a new "
                             "swarm with swarm{action:'add', swarm_id:'new', title, name, brief}.")
        swarm = Swarm.find(str(swarm_id).strip())
        if not joining and "coordinator" not in swarm.read_state()["members"]:
            raise ValueError(f"swarm {swarm.id} has no coordinator: the user leads it from the board. To lead "
                             f"it, call swarm{{action:'resume', swarm_id:'{swarm.id}'}} first.")
        return swarm

    def me(self, state: dict[str, Any]) -> dict[str, Any]:
        return state["members"].get(self.member, {})

    def view(self, state: dict[str, Any]) -> tuple[list[str], bool]:
        """(channels, sees everything) for this member."""
        return self.me(state).get("channels", []), not self.is_worker

    def concerns(self, state: dict[str, Any], msg: dict[str, Any], mentions_only: bool) -> bool:
        channels, everything = self.view(state)
        if msg["agent"] == self.member:
            return False
        if addressed_to(self.member, msg["text"], channels, everything):
            return True
        return not mentions_only and visible(msg, channels, everything)

    def in_view(self, state: dict[str, Any], msg: dict[str, Any]) -> bool:
        channels, everything = self.view(state)
        return (visible(msg, channels, everything) or addressed_to(self.member, msg["text"], channels, everything)
                or addressed_to(self.member, msg["text"], channels, everything, fyi=True))

    def head_note(self, swarm: Swarm) -> dict[str, int]:
        state = swarm.read_state()
        return {"head": state["head"], "you_have_read": self.me(state).get("last_read_seq", 0)}

    def mark_read(self, swarm: Swarm, seq: int) -> None:
        mark_read(swarm, self.member, seq)


def build_server() -> FastMCP:
    session = Session()
    instructions = prompts.COORDINATOR_GUIDE if not session.is_worker else (
        "You are a worker in an OpenSwarm swarm. Use read_board, post_message and swarm_wait "
        "to work with the other members; your first message has your brief and the rules.")
    mcp = FastMCP("openswarm", instructions=instructions, log_level="WARNING")

    def for_coordinator(swarm: Swarm | None, result: str) -> str:
        """A coordinator's tool result, saying which swarm it acted on and listing the
        posts for it that it has not read: they arrived while it was not in swarm_wait,
        and nothing else would show them to it."""
        if swarm is None:
            return result
        try:
            data = json.loads(result)
        except ValueError:
            return result
        if not isinstance(data, dict):
            return result
        state = swarm.read_state()
        data.setdefault("swarm_id", swarm.id)
        data.setdefault("title", state.get("title", ""))
        me = session.me(state)
        missed = unread_for_coordinator(me, swarm.messages(me.get("last_read_seq", 0)))
        if missed:
            nums = ", ".join(f"#{m['seq']}" for m in missed[:10]) + (", …" if len(missed) > 10 else "")
            data["for_you"] = (f"{len(missed)} post{'s' if len(missed) > 1 else ''} for you that you have not "
                               f"read ({nums}). Read them with read_board, act on them, then keep waiting "
                               f"with swarm_wait{{swarm_id: \"{swarm.id}\"}}.")
        return _json(data)

    # ---- board tools (everyone) ---------------------------------------------

    def _post_message(swarm: Swarm, text: str, channel: str | None) -> str:
        if not text.strip():
            raise ValueError("text is empty")
        state = swarm.read_state()
        target = check_channel(state, channel or (session.me(state).get("channels") or [MAIN])[0])
        seq = swarm.post(session.member, text, target)
        sent = delivery(swarm.read_state(), session.member, text)
        wakes = sent["wakes"]
        ensure_daemon(swarm)
        result: dict[str, Any] = {"status": "posted", "seq": seq, "channel": target, "wakes": wakes}
        if sent["fyi"]:
            result["fyi"] = sent["fyi"]
        if sent["to_user"]:
            result["user"] = ("the user sees this only if they read the board; it wakes no one and may "
                              "never get an answer, so do not wait for one")
        if sent["unknown"]:
            ended = set(team.workers(swarm.read_state(), ended=True))
            result["warning"] = "; ".join(
                f"@{n} was ended: revive it first with swarm{{action:'revive', name:'{n}'}}" if n in ended
                else f"nobody live matches @{n}" for n in sent["unknown"])
        elif not wakes and not sent["to_user"]:
            result["note"] = "nobody was @mentioned, so nobody is woken by this post"
        if not session.is_worker and not wakes and "[done]" in text:
            result["next"] = ("Report to the user and keep the workers: the user may want something redone, and "
                              "parked workers cost nothing. End the swarm (swarm{action:'kill', name:'all'}) only "
                              "when the user says so. If this swarm taught you something to do differently next "
                              "time, or the user corrected you, update your lessons with swarm{action:'lessons'}.")
        return _json(result)

    def _read_board(swarm: Swarm, since: int | None, limit: int, seqs: list[int] | None,
                    channel: str | None, status: bool) -> str:
        if status:
            return _status(swarm)
        state = swarm.read_state()
        if seqs:
            wanted = set(seqs)
            msgs = [m for m in swarm.messages(min(wanted) - 1) if m["seq"] in wanted]
            return _json({"messages": msgs, **session.head_note(swarm)})
        start = session.me(state).get("last_read_seq", 0) if since is None else max(0, since)
        msgs = swarm.messages(start)
        if channel == "*":
            pass
        elif channel:
            msgs = [m for m in msgs if channel_of(m) == channel.lstrip("#").lower()]
        else:
            msgs = [m for m in msgs if session.in_view(state, m)]
        limit = max(1, min(limit, 200))
        page, more = msgs[:limit], len(msgs) > limit
        if not channel or channel == "*":
            # Everything up to the head is read, except what did not fit on this page.
            session.mark_read(swarm, page[-1]["seq"] if more else max([state["head"]] + [m["seq"] for m in page]))
        result: dict[str, Any] = {"messages": page, **session.head_note(swarm)}
        if more:
            result["more"] = f"{len(msgs) - limit} more; call read_board{{since: {page[-1]['seq']}}}"
        return _json(result)

    # The board tools. A worker's act on its own swarm; the coordinator's name the swarm.
    SWARM_ARG = "`swarm_id`: the swarm you lead (from add or list); every call names it."
    POST_DOC = """Post a message to the swarm's shared board. Start it with @name for each member who
        must act next (@coordinator, a worker, @all, or @#channel for everyone in a channel):
        only those are woken. Members who only need to know go after "fyi" (`fyi @a @b`): they
        are not woken and see the post when they next read the board. Cite earlier posts by
        number (#12) instead of repeating them.
        `channel`: where to post (default: your home channel, else main)."""
    READ_DOC = """Read posts from the board, oldest first. By default returns the posts in your view
        (main, your channels, and anything that @mentions you, fyi included) that you have not
        read yet.
        `since`: read everything after that post number (0 = from the start).
        `seqs`: fetch specific posts. `channel`: one channel's posts, or "*" for all channels.
        `status`: instead of posts, every member's state, wake mode and read/post positions."""
    WAIT_DOC = """Wait for the next post that concerns you. Pass the highest post number you have
        actually read as `since` (not the board head). mentions_only=true wakes you only for
        @you, @all or @#your-channel; false wakes you for any post in your view."""
    if session.is_worker:
        def post_message(text: str, channel: str | None = None) -> str:
            return _post_message(session.require(), text, channel)

        def read_board(since: int | None = None, limit: int = READ_LIMIT, seqs: list[int] | None = None,
                       channel: str | None = None, status: bool = False) -> str:
            return _read_board(session.require(), since, limit, seqs, channel, status)

        async def swarm_wait(since: int, mentions_only: bool = True) -> str:
            return _park(session.require(), since, mentions_only)

        WAIT_DOC += """
        This parks you; end your turn right after it. You are restarted when a post concerns
        you, and waiting costs nothing."""
    else:
        def post_message(swarm_id: str, text: str, channel: str | None = None) -> str:
            swarm = session.find(swarm_id)
            return for_coordinator(swarm, _post_message(swarm, text, channel))

        def read_board(swarm_id: str, since: int | None = None, limit: int = READ_LIMIT,
                       seqs: list[int] | None = None, channel: str | None = None, status: bool = False) -> str:
            swarm = session.find(swarm_id)
            return for_coordinator(swarm, _read_board(swarm, since, limit, seqs, channel, status))

        async def swarm_wait(swarm_id: str, since: int, mentions_only: bool = True, timeout: int | None = None) -> str:
            swarm = session.find(swarm_id)
            limit = timeout or int(os.environ.get("OPENSWARM_WAIT_TIMEOUT") or 600)
            return for_coordinator(swarm, await _coordinator_wait(swarm, since, mentions_only, max(5, limit)))

        POST_DOC += "\n        " + SWARM_ARG
        READ_DOC += "\n        " + SWARM_ARG
        WAIT_DOC += """
        This blocks until a post concerns you, every worker is idle (nobody is coming), or
        `timeout` seconds pass (default 600, or $OPENSWARM_WAIT_TIMEOUT); then read and act. If
        your client cuts tool calls off sooner, pass a smaller timeout. After a [timeout], call
        it again: workers cannot reach you while you are not waiting.
        """ + SWARM_ARG
    mcp.tool(description=POST_DOC)(post_message)
    mcp.tool(description=READ_DOC)(read_board)
    mcp.tool(description=WAIT_DOC)(swarm_wait)

    def _park(swarm: Swarm, since: int, mentions_only: bool) -> str:
        state = swarm.read_state()
        since = max(0, min(since, state["head"]))
        pending = [m for m in swarm.messages(since) if session.concerns(state, m, mentions_only)]
        if pending:
            session.mark_read(swarm, pending[-1]["seq"])
            return _json({"status": "not parked: these posts already concern you", "messages": pending,
                          **session.head_note(swarm)})
        swarm.update_member(session.member, wake_mode="mentions" if mentions_only else "any", wait_since=since)
        return ("Parked. End your turn now. You will be restarted when a post "
                + ("@mentions you." if mentions_only else "arrives."))

    async def _coordinator_wait(swarm: Swarm, since: int, mentions_only: bool, timeout: int) -> str:
        # Mark the coordinator as reachable while it waits; the board warns when it is not.
        swarm.update_member(session.member, waiting_beat=time.time())
        try:
            return await _wait_loop(swarm, since, mentions_only, timeout)
        finally:
            swarm.update_member(session.member, waiting_beat=None)

    async def _wait_loop(swarm: Swarm, since: int, mentions_only: bool, timeout: int) -> str:
        deadline = time.monotonic() + timeout
        idle_since: float | None = None
        last_ensure = 0.0
        last_beat = time.monotonic()
        while True:
            state = swarm.read_state()
            msgs = swarm.messages(since)
            if any(session.concerns(state, m, mentions_only) for m in msgs):
                return _deliver(swarm, msgs, "posts for you")
            live = {n: m for n, m in state["members"].items() if m["role"] == "worker" and m["state"] in LIVE_STATES}
            board = None
            busy = []
            for name, member in live.items():
                if member["state"] in ("starting", "working") or member.get("interrupted") or about_to_wake(member):
                    busy.append(name)
                else:
                    board = board if board is not None else swarm.messages(0)
                    if wake_trigger(name, member, board) is not None:
                        busy.append(name)
            if busy:
                idle_since = None
            else:
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since >= IDLE_CONFIRM_SECONDS or not live:
                    note = ("[idle] no worker is working or about to be woken: nobody will post "
                            "until you hand out the next step (or finish).")
                    quiet = [f"{n} ended its last turn without posting; it said: {m['last_reply']}"
                             for n, m in live.items() if m.get("last_reply")]
                    if quiet:
                        note += "\n" + "\n".join(quiet)
                    return _deliver(swarm, msgs, note)
            if time.monotonic() >= deadline:
                who = f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} still working" if busy else \
                    "workers are still finishing"
                return _json({"status": f"[timeout] nothing for you yet; {who} and will post to you. While you are "
                                        "not in swarm_wait their posts cannot reach you: if you end your turn now, "
                                        "you will not see them until the user writes to you again. Call "
                                        f"swarm_wait{{swarm_id: \"{swarm.id}\", since: {since}}} again now.",
                              **session.head_note(swarm)})
            if time.monotonic() - last_ensure > 10:
                ensure_daemon(swarm)
                last_ensure = time.monotonic()
            if time.monotonic() - last_beat >= WAIT_BEAT:
                swarm.update_member(session.member, waiting_beat=time.time())
                last_beat = time.monotonic()
            await anyio.sleep(WAIT_POLL)

    def _deliver(swarm: Swarm, msgs: list[dict[str, Any]], status: str) -> str:
        page = msgs[:READ_LIMIT]
        if page:
            session.mark_read(swarm, page[-1]["seq"])
        result: dict[str, Any] = {"status": status, "messages": page, **session.head_note(swarm)}
        if len(msgs) > len(page):
            result["more"] = f"{len(msgs) - len(page)} more; call read_board"
        return _json(result)

    # ---- swarm management --------------------------------------------------

    @mcp.tool()
    def swarm(action: Literal["add", "status", "kill", "revive", "model", "models", "limits", "title", "channel",
                              "list", "resume", "guide", "lessons", "plan"],
              name: str | None = None, brief: str | None = None, backend: str | None = None,
              model: str | None = None, cwd: str | None = None, tasks: list[str] | None = None,
              n: int | None = None, fork: str | None = None, workspace: str | None = None,
              channels: list[str] | None = None, op: str | None = None, channel: str | None = None,
              topic: str | None = None, title: str | None = None, swarm_id: str | None = None,
              limits: dict[str, float] | None = None, text: str | None = None,
              plan: dict[str, Any] | None = None, effort: str | None = None) -> str:
        """Manage the swarm. Actions:
        `swarm_id`: the swarm to act on (from add or list). The coordinator passes it to every
        action except list, models, guide and lessons; add with swarm_id "new" and a title
        starts a new swarm. Workers act on their own swarm and leave it out.
        - add{name, brief, title?, backend?, model?, effort?, cwd?, tasks?, n?, fork?, workspace?, channels?, limits?}:
          start a worker in its own agent session. The brief is posted on the board as
          "@name <brief>" and is everything the worker knows: what it owns, what it must not
          touch, what done looks like, and to post "@coordinator [done] ..." when finished.
          backend: a harness from `models` (default: the harness you run in).
          effort: the worker's reasoning effort, in the values `models` lists for its backend
          (default: the CLI's own).
          tasks: one slice per worker -> name-1..name-k (brief is the shared part); n: k copies.
          fork: "<member>" or "coordinator" to start from that conversation instead of cold.
          workspace: "inherit" (default, shared checkout) | "worktree" | "clone" for authors
          who edit while others do. channels: put the worker in these channels.
          swarm_id "new" creates the swarm and needs `title`: a short name for the job,
          shown to the user (e.g. "parser rewrite"); title on another add renames the swarm.
          limits: when a turn counts as stuck, in minutes: {stall_minutes, grace_minutes,
          max_minutes} (see `limits`).
        - status: members, their state (starting/working/waiting/killed), turns, positions.
        - kill{name}: end a worker (or a name-N group; "all": every worker, which ends the swarm).
          Its conversation and workspace are kept, and nothing wakes it until it is revived.
        - revive{name}: bring an ended worker (or group, or "all") back, parked; mention it to
          continue its conversation.
        - model{name, model?, effort?}: switch a worker's model and/or reasoning effort from its
          next turn (e.g. after quota); effort "" goes back to the CLI's default.
        - models: available worker CLIs and what each worker runs.
        - limits{name, limits?}: a turn is never stopped for being long, only for doing
          nothing. After stall_minutes (default 20) without output or CPU use you get a
          [stalled] post; grace_minutes (default 10) later the turn is stopped; max_minutes
          (default 360, 0 = none) caps any turn. Sets a worker's (or group's) limits, at
          once, also for a running turn; without limits, shows them.
        - title{title}: rename the swarm.
        - plan{plan?}: the shape of the swarm that the board and `watch` show as progress: the goal,
          one task per worker, and the workers grouped into threads. Without plan it reads the plan
          on disk; with plan it saves
          `{"status": "active"|"closed", "goal": {"title", "line"}, "tasks": {"<member>": {"title",
          "progress": {"done", "total"}}}, "threads": [{"id", "title", "goal", "members": [...]}]}`
          and answers with a warning for anything unusable (a live worker with no task, a thread
          without a title, a field the contract has no room for) instead of dropping it. A task's
          state is never written here: it comes from what the members posted. Keep it current as
          workers finish, and set status "closed" with the `[done]` post that ends the swarm.
        - channel{op: create|subscribe|unsubscribe|list|archive, channel, topic?, name?}.
        - list: your swarms, newest first. resume: restart a swarm's daemon after a restart
          and show its status; on a swarm the user started on the board, it makes you its
          coordinator (do this when the user asks you to take one over).
        - guide: the full coordinator guide.
        - lessons{text?}: what you learned in earlier swarms (also shown by the first add).
          With text, replace them all with text: add, merge and drop lessons as you see fit.
        Workers can use status, models, and add/kill/model/channel-subscribe for their own helpers."""
        if action == "guide":
            text = lessons.read().strip()
            return prompts.COORDINATOR_GUIDE + (f"\n## Your lessons from earlier swarms\n\n{text}\n" if text else "")
        if action in ("list", "resume", "title", "lessons", "plan") and session.is_worker:
            raise ValueError(f"only the coordinator can use {action!r}")
        if session.is_worker:
            if swarm_id and str(swarm_id).strip() not in (session.require().id, ""):
                raise ValueError("a worker acts only on its own swarm; leave swarm_id out")
            current: Swarm | None = session.require()
        elif action in ("list", "lessons") or (action == "models" and not swarm_id):
            current = None
        elif action == "add" and str(swarm_id or "").strip().lower() == "new":
            current = None
        else:
            current = session.find(swarm_id, joining=action == "resume")
        if action == "models":
            return for_coordinator(current, _models(current)) if not session.is_worker else _models(current)
        if action == "list":
            return _json({"swarms": Swarm.list_all()[:20]})
        if action == "lessons":
            if text is None:
                return _json({**_lessons(), "path": str(lessons.path())})
            saved = lessons.write(text)
            return _json({"status": "saved", "characters": len(saved), "path": str(lessons.path()),
                          "note": "earlier versions are kept in " + str(lessons.history())})
        if action == "add":
            out = _add(current, name, brief, title, backend, model, effort, cwd, tasks, n, fork, workspace,
                       channels, watchdog.clean(limits))
        elif current is None:
            raise ValueError(f"unknown action {action!r}")
        elif action == "resume":
            joined = team.take_over(current, default_backend())
            ensure_daemon(current)
            out = _status(current)
            if joined:
                out = _json({**json.loads(out), "note": "You now lead this swarm, which the user started on the "
                             "board. Catch up with read_board{since: 0}, then carry on as its coordinator."})
        elif action == "title":
            if not title or not title.strip():
                raise ValueError("title needs title")
            with current.edit() as state:
                state["title"] = title.strip()
            out = _json({"status": "titled", "title": title.strip()})
        elif action == "plan":
            out = _plan(current, plan)
        elif action == "status":
            out = _status(current)
        elif action == "kill":
            out = _kill(current, name)
        elif action == "revive":
            out = _revive(current, name)
        elif action == "model":
            out = _set_model(current, name, model, effort)
        elif action == "limits":
            out = _limits(current, name, limits)
        elif action == "channel":
            out = _channel(current, op, channel, topic, name)
        else:
            raise ValueError(f"unknown action {action!r}")
        if session.is_worker:
            return out
        try:
            made = Swarm.find(json.loads(out).get("swarm_id")) if current is None else current
        except (ValueError, LookupError, AttributeError):
            made = current
        return for_coordinator(made, out)

    def _plan(swarm: Swarm, data: dict[str, Any] | None) -> str:
        """The plan on disk: read it, or check a new one and save it in place."""
        if data is None:
            members = swarm.read_state().get("members") or {}
            saved, warn = projection.read_plan(swarm, members)
            return _json({"plan": saved, "warnings": warn,
                          "note": "pass plan to write it: the goal, one task per worker, the threads"})
        return _json(projection.write_plan(swarm, data))

    def _targets(state: dict[str, Any], name: str | None) -> list[str]:
        """A member name or a ``name-N`` group, limited to what this member may manage."""
        if not name:
            raise ValueError("name is required")
        members = state["members"]
        found = [name] if name in members else [k for k in members if re.fullmatch(rf"{re.escape(name)}-\d+", k)]
        found = [k for k in found if members[k]["role"] == "worker"]
        if not found:
            raise ValueError(f"no worker named {name!r}")
        if session.is_worker:
            if not all(members[k].get("parent") == session.member or k == session.member for k in found):
                raise ValueError("workers can only manage themselves and the helpers they added")
        return found

    def _everyone(state: dict[str, Any], name: str | None, ended: bool) -> list[str] | None:
        """For ``name`` "all": every worker that is live (``ended``: that was ended). Only the
        coordinator may; None for any other name."""
        if name != "all":
            return None
        if session.is_worker:
            raise ValueError('only the coordinator can act on "all"')
        found = team.workers(state, ended)
        if not found:
            raise ValueError("no worker was ended" if ended else "no worker is live")
        return found

    def _kill(swarm: Swarm, name: str | None) -> str:
        state = swarm.read_state()
        names = _everyone(state, name, ended=False) or _targets(state, name)
        if session.member in names:
            raise ValueError("you cannot end yourself; post [done] and park instead")
        kept = team.kill(swarm, names)
        result: dict[str, Any] = {"status": "ended", "names": names,
                                  "note": "their conversations are kept: swarm{action:'revive', name} brings them back"}
        if kept:
            result["workspaces"] = f"kept (merge their branches, then delete): {', '.join(kept)}"
        return _json(result)

    def _revive(swarm: Swarm, name: str | None) -> str:
        state = swarm.read_state()
        names = _everyone(state, name, ended=True) or _targets(state, name)
        live = [k for k in names if state["members"][k]["state"] != "killed"]
        if live:
            raise ValueError(f"{', '.join(live)} {'is' if len(live) == 1 else 'are'} not ended")
        fresh = team.revive(swarm, names)
        result: dict[str, Any] = {"status": "revived", "names": names,
                                  "note": "parked; mention them to continue: posts made while they were ended "
                                          "did not reach them, so say what to do or cite the posts"}
        if fresh:
            result["fresh"] = f"no conversation yet, so they start again from their brief: {', '.join(fresh)}"
        return _json(result)

    def _set_model(swarm: Swarm, name: str | None, model: str | None, effort: str | None = None) -> str:
        if not model and effort is None:
            raise ValueError("model or effort is required (see action 'models')")
        if not name or name == session.member:
            if not session.is_worker:
                raise ValueError("the coordinator runs in your own harness: switch its model there")
            name = session.member
        with swarm.edit() as state:
            names = _targets(state, name)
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
            result = {"status": "switched", "names": names, "model": first["model"], "effort": first["effort"],
                      "note": "applies from each worker's next turn; its conversation is kept"}
        ensure_daemon(swarm)
        return _json(result)

    def _limits(swarm: Swarm, name: str | None, raw: dict[str, Any] | None) -> str:
        new = watchdog.clean(raw)
        with swarm.edit() as state:
            names = _targets(state, name)
            if new and session.member in names:
                raise ValueError("ask your boss to change your own limits")
            for k in names:
                if new:
                    state["members"][k].setdefault("limits", {}).update(new)
            rows = {k: watchdog.effective(state["members"][k]) for k in names}
        return _json({"status": "set" if new else "current", "limits": rows,
                      "note": "applies at once, also to a turn that is running"})

    def _models(swarm: Swarm | None) -> str:
        rows = [{k: v for k, v in row.items() if k != "efforts"} for row in catalog()]
        result: dict[str, Any] = {"default_backend": default_backend(), "backends": rows,
                                  "note": "write a model the way its backend's model_format says; leave model "
                                          "empty for the CLI's own default"}
        if swarm is not None:
            state = swarm.read_state()
            result["workers"] = {k: f"{m['backend']}:{m.get('model') or 'default'}"
                                 for k, m in state["members"].items() if m["role"] == "worker" and m["state"] != "killed"}
        return _json(result)

    def _channel(swarm: Swarm, op: str | None, channel: str | None, topic: str | None, name: str | None) -> str:
        ops = ("create", "subscribe", "unsubscribe", "list", "archive")
        if op not in ops:
            raise ValueError(f"op must be one of {', '.join(ops)}")
        if op == "list":
            state = swarm.read_state()
            rows = [{"channel": c, "topic": info.get("topic", ""), "creator": info.get("creator"),
                     "archived": info.get("archived", False),
                     "subscribers": sorted(k for k, m in state["members"].items()
                                           if c in m.get("channels", []) and m["state"] != "killed")}
                    for c, info in state.get("channels", {}).items()]
            return _json({"channels": [{"channel": MAIN, "topic": "everyone"}] + rows})
        chan = (channel or "").lstrip("#").lower()
        if not NAME_RE.match(chan) or chan == MAIN:
            raise ValueError("channel must be a lowercase name other than main")
        with swarm.edit() as state:
            table = state.setdefault("channels", {})
            if op in ("create", "archive") and session.is_worker:
                raise ValueError(f"only the coordinator can {op} channels")
            if op == "create":
                if chan in table:
                    raise ValueError(f"#{chan} exists")
                table[chan] = {"topic": topic or "", "creator": session.member, "archived": False}
                return _json({"status": "created", "channel": chan})
            if chan not in table:
                raise ValueError(f"no channel #{chan}")
            if op == "archive":
                table[chan]["archived"] = True
                return _json({"status": "archived", "channel": chan,
                              "note": f"no more posts; history stays readable with read_board{{channel:'{chan}'}}"})
            names = _targets(state, name or session.member)
            for k in names:
                subs = state["members"][k].setdefault("channels", [])
                if op == "subscribe" and chan not in subs:
                    if table[chan].get("archived"):
                        raise ValueError(f"#{chan} is archived")
                    subs.append(chan)
                elif op == "unsubscribe" and chan in subs:
                    subs.remove(chan)
        return _json({"status": op + "d", "channel": chan, "names": names,
                      "note": "sees new posts from now on; read_board{channel} for the history"})

    def _add(swarm: Swarm | None, name: str | None, brief: str | None, title: str | None, backend: str | None,
             model: str | None, effort: str | None,
             cwd: str | None,
             tasks: list[str] | None, n: int | None, fork: str | None, ws: str | None,
             channels: list[str] | None, worker_limits: dict[str, float] | None = None) -> str:
        if tasks and n:
            raise ValueError("pass tasks or n, not both")
        names = team.names_for(name, len(tasks) if tasks else (n or 0))
        if not brief or not brief.strip():
            raise ValueError("brief is required: it is everything the worker knows")

        title = (title or "").strip()
        if title and session.is_worker:
            raise ValueError("only the coordinator can name the swarm")
        if swarm is None and not title:
            raise ValueError("name the new swarm: pass title (a short name for the job, e.g. "
                             "\"parser rewrite\") with swarm_id \"new\"")
        # A new swarm is created only once its first workers check out.
        state = swarm.read_state() if swarm else {"cwd": os.getcwd(), "members": {}, "channels": {}}
        me = session.me(state)

        fork_session = ""
        if fork:
            fork_session, fork_backend = _fork_source(state, fork)
            if backend and backend.lower() != fork_backend:
                raise ValueError(f"a fork runs on its source's backend ({fork_backend})")
            backend = fork_backend
        if session.is_worker:  # a helper starts from what the worker that adds it runs on
            backend = backend or me.get("backend")
            channels = list(me.get("channels", [])) if channels is None else channels
            cwd = cwd or me.get("cwd")
        how = team.setup(state, backend or default_backend(), model, effort, cwd, channels, ws,
                         worker_limits, fork_session)
        created = swarm is None
        if swarm is None:
            swarm = Swarm.create(title=title, cwd=os.getcwd(), coordinator_backend=default_backend())
        elif title:
            with swarm.edit() as st:
                st["title"] = title
        briefs = [brief.strip() + (f"\n\nYour slice: {tasks[i]}" if tasks else "") for i in range(len(names))]
        added = team.add(swarm, names, briefs, how, session.member, session.member if session.is_worker else "")
        boss = session.member
        return _json({
            **(_lessons() if created else {}),
            "status": "added", "workers": added, "backend": how.backend, "model": how.model or "(CLI default)",
            "swarm_id": swarm.id, "worker_access": worker_access(),
            "watch": _cli("watch", swarm), "board": _cli("board", swarm),
            "note": f"Workers are starting with their briefs. Brief them to post @{boss} [done] when finished. "
                    + (f"Pass swarm_id \"{swarm.id}\" in every call for this swarm. Add the other workers, "
                       "give the user the watch/board commands, then call swarm_wait."
                       if not session.is_worker else "Park with swarm_wait; they will @mention you."),
        })

    def _fork_source(state: dict[str, Any], source: str) -> tuple[str, str]:
        if source == "coordinator":
            session_id = os.environ.get("OPENSWARM_COORDINATOR_SESSION")
            backend = os.environ.get("OPENSWARM_COORDINATOR_BACKEND")
            if not session_id:  # ask the harness this server runs inside
                for be in BACKENDS.values():
                    if be.coordinator_session():
                        session_id, backend = be.coordinator_session(), backend or be.name
                        break
            if not session_id:
                raise ValueError("cannot see the coordinator's session id here; set OPENSWARM_COORDINATOR_SESSION "
                                 "in this server's env, or fork from a worker")
            return session_id, backend or default_backend()
        member = state["members"].get(source)
        if not member or member["role"] != "worker":
            raise ValueError(f"no member named {source!r} to fork from")
        if not member.get("session_ready") or not member.get("session"):
            raise ValueError(f"{source} has no conversation yet (its first turn has not finished)")
        return member["session"], member["backend"]

    def _status(swarm: Swarm) -> str:
        state = swarm.read_state()
        members = []
        for name, m in state["members"].items():
            row = {"name": name, "role": m["role"], "state": m["state"],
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
        return _json({"swarm_id": swarm.id, "title": state["title"], "head": state["head"],
                      "worker_access": worker_access(), "watch": _cli("watch", swarm), "board": _cli("board", swarm),
                      "channels": sorted(state.get("channels", {})), "members": members})

    return mcp


def main() -> None:
    compat.run_stdio(build_server())
