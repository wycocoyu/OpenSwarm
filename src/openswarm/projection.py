"""The deterministic view of a swarm: ``plan.json`` and the ``SwarmProjection`` reducer.

A board is easier to read when someone has said what the team is *meant* to be doing.
That is ``plan.json``: the coordinator's own goal, one task per worker, and the workers
grouped into threads. It is written with ``swarm{action:"plan"}``, which validates it and
answers with warnings instead of quietly dropping what it did not like.

Nothing here asks a model to describe the swarm. :func:`project` reduces the files on disk
(``state.json``, ``board.jsonl``, ``plan.json``, ``logs/``) into one read-only object that
the web board and the command line both render, so neither of them derives anything itself.

Why a reducer is the whole point: a view built on guesses reads wrong at exactly the moment
it matters. Status comes from what the swarm *wrote* — a ``[done]``, ``[blocked]`` or
``[waiting:@coordinator]`` tag on a member's last post, an ``[error]``, ``[quota]`` or
``[stalled]`` post from ``openswarm``, the ``state``/``error``/``stalled_since`` fields the
daemon keeps — never from how long a post is or whether it ends in a question mark. A worker
that finished its turn and is parked with an unanswered report is ``review``, not
``active``: the board must never show work running that is not running.

``logs/`` is read only for the live step of a worker whose turn really is running
(:func:`openswarm.progress.current_activity`), and a path written on the board becomes a
file the board serves only through :func:`resolve_media`.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import progress
from .harnesses import is_quota_error
from .store import Swarm, USER, _write_json, mentions

PLAN_NAME = "plan.json"
PLAN_VERSION = 1
PLAN_STATUSES = ("active", "closed")

REEL_LIMIT = 24                    # frames kept; the newest post of a path wins
MEDIA_MAX_BYTES = 8 * 1024 * 1024  # a screenshot bigger than this is not a screenshot
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

ATTENTION_LIMIT = 12               # asks for the user kept: a board should not shout past these
TEXT_LIMIT = 160                   # the line an attention or reel entry shows

# A tag is a member saying what it is, so only these words count, and only where a
# declaration sits: at the head of the post (after an optional "who" prefix), starting a
# line, or as its last word. The same word inside a sentence quotes somebody else.
OPEN_TAGS = ("done", "closed", "approved", "blocked", "waiting", "stalled", "error", "quota", "stopped", "idle")
_TAG_HEAD_RE = re.compile(r"^\[(%s)(?::([^\]]*))?\]" % "|".join(OPEN_TAGS), re.I)
_TAG_TAIL_RE = re.compile(r"\[(%s)(?::([^\]]*))?\][ \t.。,，!！~]*$" % "|".join(OPEN_TAGS), re.I)
_WHO_RE = re.compile(r"^@?[a-z][a-z0-9_.-]*[ \t]*[:：]?[ \t]+", re.I)
# ``openswarm`` reports a failed turn as ``@boss [error] name's turn failed: ...``.
_SYSTEM_RE = re.compile(r"\[(error|quota|stalled)\]\s+([a-z][a-z0-9_-]*)", re.I)
_SHOT_RE = re.compile(r"screenshot[ \t]*:[ \t]*([^\s|]+)(?:[ \t]*\|[ \t]*(.*))?$", re.I | re.M)

TASK_RANK = {"blocked": 0, "active": 1, "review": 2, "queued": 3, "done": 4, "stopped": 5}
# A deadlock stops every member at once, so it is only outranked by a question already put
# to the user; a single wait is the weakest of these.
ATTENTION_RANK = {"needs_user": 0, "waiting_cycle": 1, "quota": 2, "error": 2, "stalled": 3, "waiting_on": 4}
MEMBER_STATUSES = ("retired", "error", "quota", "stalled", "working", "waiting_on", "idle")
TASK_STATES = ("done", "stopped", "blocked", "active", "review", "queued")
THREAD_STATES = ("needs_user", "error", "blocked", "queued", "active", "review", "done", "stopped")
TASK_FIELDS = ("title", "progress")
UNASSIGNED = "unassigned"
NO_PLAN = "tasks"


def plan_path(swarm: Swarm) -> Path:
    return swarm.dir / PLAN_NAME


def tag_of(text: str) -> tuple[str, str] | None:
    """The state tag a post declares about itself, with whatever it names: ``("waiting", "@b")``.

    Only the head (after an optional ``who`` prefix), a line of its own or the tail of the
    post count. ``proto said [done] but I rejected it`` quotes a tag; it declares nothing.
    """
    body = str(text or "").strip()
    if not body:
        return None
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        for probe in (line, _WHO_RE.sub("", line, count=1)):
            hit = _TAG_HEAD_RE.match(probe)
            if hit:
                return (hit.group(1).lower(), (hit.group(2) or "").strip())
    hit = _TAG_TAIL_RE.search(body)
    return (hit.group(1).lower(), (hit.group(2) or "").strip()) if hit else None


def _wait_target(text: str, tag: str, author: str) -> str:
    """The peer a waiting post points at when its tag carries no name.

    A mention written after the tag leads: that is where a name goes once the post has already
    said whom it greets. Otherwise a single mention anywhere in the post is the one it waits on.
    """
    body = str(text or "")
    at = body.lower().find(f"[{tag}]") if tag else -1
    if at < 0:
        return ""
    after = [name for name in mentions(body[at:]) if name not in (author, "all")]
    if after:
        return after[0]
    named = [name for name in mentions(body) if name not in (author, "all")]
    return named[0] if len(named) == 1 else ""


# ---- plan.json -------------------------------------------------------------

def validate_plan(raw: Any, members: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    """The plan to store, and every warning about it.

    Nothing is dropped quietly: a thread without a title, a live worker no thread claims, a
    member given a role but no task, a progress counter that cannot be read — each is kept,
    repaired with a placeholder where the board needs one, and reported. Only a body that is
    not an object at all is refused, since then there would be no plan to show at all. Task
    and thread names are checked against ``members``, so an empty roster (a plan written before
    the first worker) cannot say whether a name is a typo; :func:`read_plan` says it later.
    """
    if not isinstance(raw, dict):
        raise ValueError('send plan as an object: {"goal": {...}, "tasks": {...}, "threads": [...]}')
    warn: list[str] = []
    names = set(members or {})
    live = {n for n, m in (members or {}).items() if n != USER and m.get("state") != "killed"
            and m.get("role") != "coordinator"}

    status = str(raw.get("status") or "active").strip().lower()
    if status not in PLAN_STATUSES:
        warn.append(f'status {status!r} is not one of {" or ".join(PLAN_STATUSES)}: read as "active"')
        status = "active"

    version = raw.get("version")
    if version is not None and version != PLAN_VERSION:
        warn.append(f"version {version!r} is not version {PLAN_VERSION}: stored as {PLAN_VERSION}")

    goal = _goal(raw.get("goal"), warn)
    tasks = _tasks(raw.get("tasks"), names, warn)
    threads = _threads(raw.get("threads"), names, tasks, warn)
    if threads:
        grouped = {name for thread in threads for name in thread["members"]}
        for name in sorted(set(tasks) - grouped):
            warn.append(f"{name} has a task but no thread: it shows under Unassigned")
    for name in sorted(live - set(tasks)):
        warn.append(f"{name} is live with no task: the board cannot show how far it has got")
    plan: dict[str, Any] = {"version": PLAN_VERSION, "status": status, "goal": goal, "tasks": tasks}
    if threads:
        plan["threads"] = threads
    return plan, warn


def _goal(value: Any, warn: list[str]) -> dict[str, str]:
    if value is None:
        warn.append("no goal: the board has nothing to say what this swarm is for")
        return {"title": "", "line": ""}
    if isinstance(value, str):
        return {"title": value.strip(), "line": ""}
    if not isinstance(value, dict):
        warn.append("goal must be an object {title, line} or a sentence: ignored")
        return {"title": "", "line": ""}
    return {"title": str(value.get("title") or "").strip(), "line": str(value.get("line") or "").strip()}


def _tasks(value: Any, names: set[str], warn: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if value is None:
        warn.append("no tasks: the board cannot show progress until each worker has one")
        return out
    if not isinstance(value, dict):
        warn.append("tasks must be an object of member name -> task: ignored")
        return out
    for name, item in value.items():
        if not _NAME_RE.match(str(name)):
            warn.append(f"task {name!r} is not a member name: ignored")
            continue
        if names and name not in names:
            warn.append(f"task {name!r} belongs to no member of this swarm")
        out[name] = _task(str(name), item, warn)
    return out


def _task(name: str, value: Any, warn: list[str]) -> dict[str, Any]:
    """One member's task: a title, and how far it has got when the coordinator counts.

    A task's *state* is never written here: the reducer derives it from the board, so a plan
    cannot claim a finished piece that nobody shipped. Any other field is reported and ignored.
    """
    if isinstance(value, str):
        return {"title": value.strip(), "progress": None}
    if not isinstance(value, dict):
        warn.append(f"task {name!r} must be a sentence or an object: ignored")
        return {"title": "", "progress": None}
    extra = sorted(key for key in value if key not in TASK_FIELDS)
    if extra:
        warn.append(f"task {name!r} has fields the contract has no room for: "
                    f"{', '.join(extra)}: state comes from the board, the rest is ignored")
    done: dict[str, int] | None = None
    raw_progress = value.get("progress")
    if raw_progress is not None:
        numbers = (raw_progress.get("done"), raw_progress.get("total")) if isinstance(raw_progress, dict) else None
        if numbers is None:
            warn.append(f"task {name!r} progress must be {{done, total}}: ignored")
        else:
            try:
                pairs = (int(numbers[0] or 0), int(numbers[1] or 0))
            except (TypeError, ValueError):
                warn.append(f"task {name!r} progress must be whole numbers: ignored")
            else:
                if pairs[0] < 0 or pairs[1] < 0 or pairs[0] > pairs[1]:
                    warn.append(f"task {name!r} progress {pairs[0]}/{pairs[1]} does not add up: ignored")
                else:
                    done = {"done": pairs[0], "total": pairs[1]}
    return {"title": str(value.get("title") or "").strip(), "progress": done}


def _threads(value: Any, names: set[str], tasks: dict[str, Any], warn: list[str]) -> list[dict[str, Any]]:
    if value is None:
        warn.append("no threads: the board lists every task under one heading")
        return []
    if not isinstance(value, list):
        warn.append("threads must be a list of {id, title, goal, members}: ignored")
        return []
    out: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for index, entry in enumerate(value):
        if not isinstance(entry, dict):
            warn.append(f"thread #{index + 1} must be an object: ignored")
            continue
        thread_id = str(entry.get("id") or "").strip().lower() or f"thread-{index + 1}"
        title = str(entry.get("title") or "").strip()
        if not title:
            warn.append(f"thread {thread_id!r} has no title: shown as {thread_id!r}")
            title = thread_id
        if thread_id in seen:
            warn.append(f"thread id {thread_id!r} is used twice: the second one is ignored")
            continue
        seen[thread_id] = title
        raw_members = entry.get("members")
        if raw_members is None:
            warn.append(f"thread {title!r} names no members")
            raw_members = []
        elif not isinstance(raw_members, list):
            warn.append(f"thread {title!r} members must be a list: ignored")
            raw_members = []
        keep: list[str] = []
        for member in raw_members:
            name = str(member).strip().lower()
            if not name:
                continue
            if names and name not in names:
                warn.append(f"thread {title!r} names {name!r}, which is not a member of this swarm")
                continue
            if name in seen:
                warn.append(f"{name} is in two threads ({seen[name]!r} and {title!r}): it stays in the first")
                continue
            seen[name] = title
            keep.append(name)
            if name not in tasks:
                warn.append(f"{name} is grouped in {title!r} but has no task to show")
        out.append({"id": thread_id, "title": title, "goal": str(entry.get("goal") or "").strip(),
                    "members": keep})
    return out


_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def read_plan(swarm: Swarm,
             members: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, list[str]]:
    """The plan on disk and the warnings about it, ``(None, [])`` when there is no plan.

    A plan that cannot be read is still a plan the coordinator tried to save: the board
    shows the swarm without one and says why, rather than raising at whoever is only looking.
    ``members`` is passed where they are already in hand, so the warnings about a live worker
    no task covers reach a viewer as well as the writer.
    """
    path = plan_path(swarm)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, []
    except OSError as exc:
        return None, [f"plan.json cannot be read: {exc}"]
    if not raw.strip():
        return None, []
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, [f"plan.json is not JSON ({exc}): the board shows the swarm without a plan"]
    try:
        return validate_plan(data, members)
    except ValueError as exc:
        return None, [f"plan.json is unusable ({exc}): the board shows the swarm without a plan"]


def write_plan(swarm: Swarm, raw: Any) -> dict[str, Any]:
    """Check ``raw``, then store it in place under the swarm's lock."""
    with swarm.locked():
        plan, warn = validate_plan(raw, (swarm.read_state().get("members") or {}))
        _write_json(plan_path(swarm), plan)
    return {"status": "planned", "tasks": len(plan["tasks"]), "threads": len(plan.get("threads", [])),
            "closed": plan["status"] == "closed", "warnings": warn, "path": str(plan_path(swarm))}


# ---- the reducer -----------------------------------------------------------

def project(swarm: Swarm, state: dict[str, Any] | None = None,
            messages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The whole view of a swarm, in one pass over its files. Deterministic: the same board
    always projects the same object, which is what lets every viewer cache it by ETag."""
    state = state if state is not None else swarm.read_state()
    messages = messages if messages is not None else swarm.messages(0)
    members = state.get("members") or {}
    plan, plan_warnings = read_plan(swarm, members)
    own: dict[str, list[dict[str, Any]]] = {}
    called: dict[str, int] = {}
    for msg in messages:
        author = str(msg.get("agent", ""))
        own.setdefault(author, []).append(msg)
        hit = tag_of(str(msg.get("text", "")))
        if hit and hit[0] in ("waiting", "blocked"):
            continue  # a post asking somebody is not that somebody answering
        # being woken is not being answered: a wait clears when somebody names it
        for name in mentions(str(msg.get("text", ""))):
            if name != author and name != "all":
                called[name] = max(called.get(name, 0), int(msg.get("seq", 0)))
    markers: dict[str, dict[str, tuple[int, str]]] = {}
    for msg in messages:
        if msg.get("agent") != "openswarm":
            continue
        for kind, name in _SYSTEM_RE.findall(str(msg.get("text", ""))):
            markers.setdefault(name, {})[kind.lower()] = (int(msg.get("seq", 0)), str(msg.get("text", "")))

    rows = {name: _member_row(swarm, name, member, own.get(name, []), markers.get(name, {}),
                              called.get(name, 0), (plan or {}).get("tasks", {}).get(name))
            for name, member in members.items()}
    for row in rows.values():
        row["thread"] = _thread_of(plan, row["name"])
    closed = _closed(plan, rows, messages)
    if closed:
        for row in rows.values():
            task = row.get("task")
            if task is not None and task["state"] in ("active", "review", "done"):
                task["state"] = "done"  # closing says the work that ran is in; never a queued or blocked one
    attention = _attention(rows, messages, plan)
    return {
        "swarm_id": swarm.id,
        "title": state.get("title", ""),
        "cwd": state.get("cwd", ""),
        "head": state.get("head", 0),
        "closed": closed,
        "goal": (plan or {}).get("goal"),
        "plan": {"present": plan is not None, "status": (plan or {}).get("status", "active"),
                 "warnings": plan_warnings},
        "progress": {"done": sum(1 for r in rows.values() if r.get("task") and r["task"]["state"] == "done"),
                     "total": sum(1 for r in rows.values() if r.get("task") is not None)},
        "counts": _counts(rows),
        "members": sorted(rows.values(), key=lambda r: (r["role"] != "coordinator", r["name"])),
        "attention": attention,
        "threads": _threads_of(plan, rows, attention),
        "reel": _reel(swarm, state, messages, rows),
    }


def _member_row(swarm: Swarm, name: str, member: dict[str, Any], posts: list[dict[str, Any]],
                signal: dict[str, tuple[int, str]], called_seq: int,
                task: dict[str, Any] | None) -> dict[str, Any]:
    """One member: what it is doing now, and where its task therefore stands."""
    last_seq = int(posts[-1]["seq"]) if posts else 0
    text = str(posts[-1].get("text", "")) if posts else ""
    hit = tag_of(text)
    tag, named = hit or ("", "")
    target = (named or _wait_target(text, tag, name)).lstrip("@")
    if target == name:
        target = ""  # nobody unblocks a member by being itself: [waiting:@me] names no peer
    answered = called_seq > last_seq  # someone called it after it last spoke: it is not waiting
    status = _status_of(member, signal, last_seq, tag, target, answered)
    row: dict[str, Any] = {"name": name, "role": member.get("role", "worker"), "status": status["status"],
                           "last_post_seq": last_seq, "last_tag": tag or "",
                           "waiting_on": status.get("waiting_on", ""), "source_seq": status.get("source_seq"),
                           "detail": status.get("detail", ""), "turns": member.get("turns", 0),
                           "thread": ""}
    if member.get("backend"):
        row["backend"] = member["backend"]
    if member.get("model"):
        row["model"] = member["model"]
    if status["status"] == "working":
        row["activity"] = progress.current_activity(swarm.logs, name, member)
    if member.get("role") == "coordinator":
        row["task"] = None
        return row
    if status["status"] == "retired" and task is None:
        row["task"] = None  # the plan never named it: a dead member is not a piece of progress
        return row
    task_state = _task_state(member, status["status"], posts, tag)
    row["task"] = {"member": name, "title": (task or {}).get("title", ""), "state": task_state,
                   "progress": (task or {}).get("progress") or
                               {"done": 1 if task_state == "done" else 0, "total": 1},
                   "source_seq": last_seq or None}
    return row


def _status_of(member: dict[str, Any], signal: dict[str, tuple[int, str]], last_seq: int,
               tag: str | None, target: str, answered: bool) -> dict[str, Any]:
    """What the member is doing, newest evidence first: a turn running now outranks its past."""
    mstate = member.get("state", "waiting")
    if mstate == "killed":
        return {"status": "retired"}
    if mstate in ("starting", "working"):
        return {"status": "working"}
    error = str(member.get("error") or "")
    quota_at, error_at = signal.get("quota", (0, ""))[0], signal.get("error", (0, ""))[0]
    is_quota = quota_at > error_at or (not quota_at and not error_at and error and is_quota_error(error))
    if max(quota_at, error_at) > last_seq:
        seq, text = signal["quota" if is_quota else "error"]
        return {"status": "quota" if is_quota else "error", "source_seq": seq, "detail": _line(text)}
    if error:
        return {"status": "quota" if is_quota else "error", "source_seq": last_seq or None,
                "detail": _line(error)}
    stalled_at = signal.get("stalled", (0, ""))[0]
    if member.get("stalled_since") or stalled_at > last_seq:
        text = signal.get("stalled", (0, ""))[1]
        return {"status": "stalled", "source_seq": stalled_at or last_seq or None,
                "detail": _line(text) or f"quiet since {member.get('stalled_since')}"}
    if tag in ("blocked", "waiting") and not answered:
        boss = target or str(member.get("parent") or "coordinator")
        return {"status": "waiting_on", "waiting_on": boss, "source_seq": last_seq or None,
                "detail": _line(member.get("last_reply"))}
    return {"status": "idle"}


def _task_state(member: dict[str, Any], status: str, posts: list[dict[str, Any]], tag: str | None) -> str:
    if status == "retired":
        # only the member's own tag says a finished piece: being killed after some other post
        # is a piece cut short, and showing it as shipped is the exact lie this view exists to stop
        return "done" if tag in ("done", "approved") else "stopped"
    if status in ("error", "quota", "stalled", "waiting_on"):
        return "blocked"
    if status == "working":
        return "active"
    if not posts:
        return "queued"
    if tag in ("done", "approved"):
        return "done"
    if member.get("stop"):
        return "stopped"
    return "review"


def _closed(plan: dict[str, Any] | None, rows: dict[str, dict[str, Any]],
            messages: list[dict[str, Any]]) -> bool:
    """Over when the plan says so, or when the coordinator closed it on the board with
    nothing left running and nothing answered. ``[closed]`` counts as well as ``[done]``, and
    only as the coordinator's own declaration: a tag quoted inside a sentence, an error or a
    stall nobody answered keeps the swarm open."""
    if str((plan or {}).get("status") or "").lower() == "closed":
        return True
    workers = [r for n, r in rows.items() if n != "coordinator"]
    if any(r["status"] in ("working", "error", "quota", "stalled") for r in workers):
        return False
    closing = False
    last_other = max((int(msg.get("seq", 0)) for msg in messages
                      if msg.get("agent") not in ("coordinator", "openswarm")), default=0)
    for msg in messages:
        if msg.get("agent") != "coordinator" or int(msg.get("seq", 0)) <= last_other:
            continue
        hit = tag_of(str(msg.get("text", "")))
        if hit and hit[0] in ("done", "closed"):
            closing = True
    return closing


def _counts(rows: dict[str, dict[str, Any]]) -> dict[str, int]:
    out = {status: 0 for status in MEMBER_STATUSES}
    out["blocked"] = 0
    for row in rows.values():
        out[row["status"]] += 1
        if row.get("task") and row["task"]["state"] == "blocked":
            out["blocked"] += 1
    return out


def _wait_cycles(rows: dict[str, dict[str, Any]]) -> list[list[str]]:
    """Cycles in the directed waiting graph: ``a -> b -> a`` means nobody can move, which is one
    ask for someone to re-task the pair, not two waits. Every node of a cycle is reported once,
    in the order the members were added, so the same board always projects the same chain.
    """
    waiting = {name: row["waiting_on"] for name, row in rows.items()
               if row.get("waiting_on") and row["waiting_on"] != name}
    cycles: list[list[str]] = []
    walked: set[str] = set()
    for start in waiting:
        if start in walked:
            continue
        chain: list[str] = []
        node = start
        while node in waiting and node not in chain:
            chain.append(node)
            walked.add(node)
            node = waiting[node]
        if node in chain:
            cycles.append(chain[chain.index(node):])
    return cycles


def _attention(rows: dict[str, dict[str, Any]], messages: list[dict[str, Any]],
               plan: dict[str, Any] | None) -> list[dict[str, Any]]:
    """What needs someone, worst first: the user, then a wait nobody can get out of, then a turn
    that failed, then a quiet one, then an agent waiting on a peer. Every entry names the post or
    the member it came from."""
    out: list[dict[str, Any]] = []
    last_user = max((int(m.get("seq", 0)) for m in messages if m.get("agent") == USER), default=0)
    asked = [m for m in messages if int(m.get("seq", 0)) > last_user and m.get("agent") not in (USER, "openswarm")
             and m.get("agent") in rows and USER in mentions(str(m.get("text", "")))]
    seen: list[Any] = []
    for msg in asked[-ATTENTION_LIMIT:]:
        author = str(msg.get("agent"))
        entry = {"kind": "needs_user", "member": author, "source_seq": int(msg["seq"]),
                 "thread": rows[author]["thread"], "text": _line(str(msg.get("text", "")))}
        out.append(entry)
        seen.append((author, entry["source_seq"]))
    cycles = _wait_cycles(rows)
    deadlocked = {name for cycle in cycles for name in cycle}
    for cycle in cycles:
        chain = cycle + [cycle[0]]
        oldest = min(rows[name]["source_seq"] or 0 for name in cycle)
        out.append({"kind": "waiting_cycle", "member": cycle[0], "source_seq": oldest or None,
                    "thread": rows[cycle[0]]["thread"], "chain": chain, "waiting_on": cycle[1],
                    "text": _line(" -> ".join(chain) + ": each waits on the next, nobody can move")})
    for name, row in rows.items():
        if name == "coordinator" or row["status"] == "retired" or name in deadlocked:
            continue
        kind, boss = row["status"], row["waiting_on"]
        if kind == "waiting_on":
            say = f"{name} is waiting on @{boss}"
            kind = "needs_user" if boss == USER else "waiting_on"
            if (name, row["source_seq"]) in seen:
                continue  # the same post already asked the user directly
        elif kind not in ("error", "quota", "stalled"):
            continue
        else:
            say = f"{name} is {kind.replace('_', ' ')}"
        out.append({"kind": kind, "member": name, "source_seq": row["source_seq"], "thread": row["thread"],
                    "waiting_on": boss, "text": row["detail"] or say})
    out.sort(key=lambda item: (ATTENTION_RANK.get(item["kind"], 9), item["source_seq"] or 0))
    return out[:ATTENTION_LIMIT]


def _thread_of(plan: dict[str, Any] | None, name: str) -> str:
    for thread in (plan or {}).get("threads", []) or []:
        if name in thread["members"]:
            return thread["id"]
    return ""


def _threads_of(plan: dict[str, Any] | None, rows: dict[str, dict[str, Any]],
                attention: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tasks grouped the way the coordinator grouped them. With no plan there is one bucket;
    members no thread claimed go to Unassigned, which is the hint to complete the plan
    rather than a place to park work."""
    tasks = {n: r["task"] for n, r in rows.items() if r.get("task") is not None}
    declared = list((plan or {}).get("threads", []) or [])
    unclaimed = [tasks[n] for n in sorted(tasks) if not rows[n]["thread"]]
    if declared:
        buckets = [(t, [tasks[m] for m in t["members"] if m in tasks]) for t in declared]
        if unclaimed:
            buckets.append(({"id": UNASSIGNED, "title": "Unassigned",
                             "goal": "no thread claims these: add them to plan.threads",
                             "members": [t["member"] for t in unclaimed]}, unclaimed))
    else:
        buckets = [({"id": NO_PLAN, "title": "Tasks", "goal": "",
                     "members": [t["member"] for t in tasks.values()]}, [tasks[n] for n in sorted(tasks)])]
    flagged = {item["member"] for item in attention if item["kind"] == "needs_user"}
    out: list[dict[str, Any]] = []
    for index, (thread, items) in enumerate(buckets):
        summary = {state: sum(1 for t in items if t["state"] == state) for state in TASK_STATES}
        failed = any(rows[t["member"]]["status"] in ("error", "quota") for t in items)
        urgent = any(t["member"] in flagged for t in items)
        worst = min((TASK_RANK[t["state"]] for t in items), default=TASK_RANK["queued"])
        state = ("needs_user" if urgent else "error" if failed else "blocked" if summary["blocked"] else
                 next((key for key in ("active", "review", "queued", "done", "stopped") if summary[key]), "queued"))
        out.append({"id": thread["id"], "title": thread["title"], "goal": thread["goal"], "state": state,
                    "summary": summary, "tasks": sorted(items, key=lambda t: TASK_RANK[t["state"]]),
                    "members": thread["members"], "auto_expand": state in ("needs_user", "blocked", "error"),
                    "_rank": (0 if urgent else 1, worst, 0 if not items else 1, index)})
    out.sort(key=lambda thread: thread["_rank"])
    for thread in out:
        thread.pop("_rank")
    return out


def _reel(swarm: Swarm, state: dict[str, Any], messages: list[dict[str, Any]],
          rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Screenshots the workers posted, the newest 24, each one checked before it is listed.

    A path on the board is only a claim, so :func:`resolve_media` has to accept it first:
    nothing outside this swarm's folders, no non-image and no oversized file is listed.
    """
    frames: dict[str, dict[str, Any]] = {}
    members = state.get("members") or {}
    roots: list[Path] | None = None
    for msg in messages:
        author = str(msg.get("agent", ""))
        if author in ("coordinator", USER, "openswarm") or author not in rows:
            continue
        home = members.get(author, {}).get("cwd") or state.get("cwd")
        for path, caption in _SHOT_RE.findall(str(msg.get("text", ""))):
            if roots is None:
                roots = media_roots(swarm, state)  # the same folders, resolved once a projection
            resolved, _ = resolve_media(swarm, state, path, home, roots=roots)
            if resolved is None:
                continue
            frames[str(resolved)] = {"path": str(resolved), "member": author, "seq": int(msg.get("seq", 0)),
                                     "caption": _line(str(caption or "")), "time": msg.get("time", ""),
                                     "media": f"/api/swarm/{swarm.id}/media?path={quote(str(resolved))}"}
    newest = sorted(frames.values(), key=lambda frame: frame["seq"], reverse=True)[:REEL_LIMIT]
    return sorted(newest, key=lambda frame: frame["seq"])


# ---- media whitelist -------------------------------------------------------

def media_roots(swarm: Swarm, state: dict[str, Any]) -> list[Path]:
    """Folders a screenshot may come from: the swarm's own, and the working folders this
    swarm and its members were created with."""
    out = [swarm.dir]
    for value in [state.get("cwd"), *(m.get("cwd") for m in (state.get("members") or {}).values())]:
        if value:
            out.append(Path(str(value)))
    # canonical form on both sides, so a folder reached through a link (macOS /var, a linked
    # checkout) still matches the paths resolve_media arrives at
    roots = [Path(str(root)).resolve() for root in out]
    return [root for root in roots if root.is_dir()]


def resolve_media(swarm: Swarm, state: dict[str, Any], raw: str,
                  home: str | Path | None = None,
                  roots: list[Path] | None = None) -> tuple[Path | None, str]:
    """The file behind a path written on the board, or the reason it is not one.

    Links are followed before the folder check, so a symlink inside a declared folder
    cannot hand out a file outside it, and a path that escapes never reaches the disk.
    ``roots`` lets a caller that checks many paths resolve the declared folders once.
    """
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        return None, "no path"
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        bases = [Path(str(home))] if home else []
        bases += [Path(str(state.get("cwd") or ".")), swarm.dir]
        candidate = next((base / candidate for base in bases if (base / candidate).exists()), bases[0] / candidate)
    candidate = Path(candidate).resolve()
    roots = media_roots(swarm, state) if roots is None else roots
    if not any(_inside(candidate, root) for root in roots):
        return None, "outside the folders this swarm declared"
    if not candidate.is_file():
        return None, "no such file"
    if candidate.suffix.lower() not in IMAGE_EXT:
        return None, "not an image"
    if candidate.stat().st_size > MEDIA_MAX_BYTES:
        return None, "over the size limit"
    return candidate, ""


def _inside(path: Path, root: Path) -> bool:
    try:
        return path == root or path.is_relative_to(root)
    except ValueError:
        return False


# ---- caching ---------------------------------------------------------------

def etag(data: Any) -> str:
    """A weak ETag for a projection: the same board always gives the same tag."""
    digest = hashlib.blake2b(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8"),
                             digest_size=16).hexdigest()
    return f'W/"{digest}"'


def etag_matches(header: str, value: str) -> bool:
    """Whether an ``If-None-Match`` header covers this tag (``*`` and lists included)."""
    wanted = _bare(value)
    return any(_bare(item) in (wanted, "*") for item in str(header or "").split(","))


def _bare(value: str) -> str:
    value = str(value).strip()
    return value[2:].strip('"') if value[:2].lower() == "w/" else value.strip('"')


def summary(payload: dict[str, Any], tag: str) -> dict[str, Any]:
    """The small frame the live stream sends: enough for a viewer to decide whether it
    wants to ask for the whole projection, and cheap enough to send on a poll."""
    return {"head": payload["head"], "closed": payload["closed"], "counts": payload["counts"],
            "progress": payload["progress"], "attention": payload["attention"][:5], "etag": tag}


def _line(text: Any) -> str:
    """One post, flattened to the line a list can show."""
    return " ".join(str(text or "").split())[:TEXT_LIMIT]
