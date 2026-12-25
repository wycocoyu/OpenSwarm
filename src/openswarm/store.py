"""On-disk state of a swarm: an append-only board and a roster.

One directory per swarm under ``$OPENSWARM_HOME/swarms/<id>/``:

- ``board.jsonl``  one ``{"seq", "agent", "text", "time"}`` object per line
- ``state.json``   title, board head and the roster (``members``)
- ``lock``         taken around every read-modify-write of the two files
- ``logs/``        raw output of every worker turn

Every process (coordinator server, worker servers, the daemon, ``watch``)
talks to the swarm only through this module.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

USER = "user"  # the person running the swarm, posting from the board or the command line
RESERVED = {"all", "coordinator", "openswarm", USER}
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Not after an ASCII letter or digit ("a@b.com" is an address), but right after any other
# text: "太长了@neon" calls neon.
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@#/.-])@([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])")
_CHANNEL_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@#/.-])@#([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])")
# ``fyi @a @b``: the mentions right after "fyi" only keep those members informed.
_FYI_RE = re.compile(r"(?<![A-Za-z0-9_])fyi\s*[:：]?\s*((?:@#?[A-Za-z][A-Za-z0-9_-]*[\s,，、/;；]*)+)", re.I)
MAIN = "main"

LIVE_STATES = ("starting", "working", "waiting")
WAIT_BEAT = 10  # seconds between the marks a waiting coordinator leaves in state.json
MAX_POST = 20000  # characters in one post written for someone (the user's own, a reply posted for a worker)
TRASH_DAYS = 30  # deleted swarms are kept this long in trash/


def home() -> Path:
    return Path(os.environ.get("OPENSWARM_HOME") or Path.home() / ".openswarm")


def swarms_root() -> Path:
    return home() / "swarms"


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _part(text: str, fyi: bool) -> str:
    """The part of ``text`` that calls members to act, or with ``fyi`` the mentions that
    follow "fyi" and only inform."""
    runs: list[str] = []
    rest = _FYI_RE.sub(lambda m: runs.append(m.group(1)) or " ", text)
    return " ".join(runs) if fyi else rest


def mentions(text: str, fyi: bool = False) -> set[str]:
    """Lower-cased names @mentioned in ``text`` (``all`` included) to act, or with ``fyi``
    those mentioned after "fyi" only to be informed."""
    return {m.lower() for m in _MENTION_RE.findall(_part(text, fyi))}


def channel_mentions(text: str, fyi: bool = False) -> set[str]:
    """Channels called with ``@#name`` (with ``fyi``: after "fyi")."""
    return {m.lower() for m in _CHANNEL_MENTION_RE.findall(_part(text, fyi))}


def group_of(name: str) -> str:
    """``tester`` for ``tester-2``; the name itself otherwise."""
    return re.sub(r"-\d+$", "", name)


def addressed_to(name: str, text: str, channels: Iterable[str] = (), everything: bool = False,
                 fyi: bool = False) -> bool:
    """Whether a post calls on ``name``: ``@name``, ``@all``, the group prefix of
    a numbered member (``@tester`` reaches ``tester-2``), or ``@#channel`` for a
    channel the member is in. ``everything`` members (the coordinator) answer
    to every ``@#channel``. Mentions after "fyi" do not call anyone to act; with
    ``fyi`` they are the ones checked."""
    found = mentions(text, fyi)
    if "all" in found or name in found:
        return True
    group = group_of(name)
    if group != name and group in found:
        return True
    called = channel_mentions(text, fyi) - {MAIN}
    return bool(called) and (everything or bool(called & set(channels)))


def coordinator_member(backend: str) -> dict[str, Any]:
    """The roster entry of a swarm's coordinator."""
    return {"role": "coordinator", "backend": backend, "state": "waiting", "last_read_seq": 0, "last_post_seq": 0}


def coordinator_waiting(member: dict[str, Any], at: float | None = None) -> bool:
    """Whether the coordinator is inside ``swarm_wait`` now, so a post can reach it. Its
    wait renews ``waiting_beat`` every ``WAIT_BEAT`` seconds; an older mark is left by a
    server that stopped."""
    beat = member.get("waiting_beat")
    return isinstance(beat, (int, float)) and (time.time() if at is None else at) - beat < 3 * WAIT_BEAT


def unread_for_coordinator(member: dict[str, Any], messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Posts that call on the coordinator and that it has not read yet."""
    floor = member.get("last_read_seq", 0)
    return [m for m in messages if m["seq"] > floor and m["agent"] != "coordinator"
            and addressed_to("coordinator", m["text"], (), everything=True)]


def check_channel(state: dict[str, Any], channel: str) -> str:
    """``channel`` as stored (lower case, no ``#``), or ``ValueError`` if no one can post there."""
    target = channel.lstrip("#").lower()
    if target != MAIN:
        info = state.get("channels", {}).get(target)
        if info is None:
            raise ValueError(f"no channel #{target} (see swarm{{action:'channel', op:'list'}})")
        if info.get("archived"):
            raise ValueError(f"#{target} is archived")
    return target


def delivery(state: dict[str, Any], author: str, text: str) -> dict[str, Any]:
    """Who a post by ``author`` wakes, who it only informs (``fyi``), whether it is for the
    user, and the names that match no one live."""
    live = {n: m for n, m in state["members"].items() if m["state"] != "killed"}
    wakes = sorted(n for n, m in live.items() if n != author
                   and addressed_to(n, text, m.get("channels", []), m["role"] == "coordinator"))
    fyi = sorted(n for n, m in live.items() if n != author and n not in wakes
                 and addressed_to(n, text, m.get("channels", []), m["role"] == "coordinator", fyi=True))
    named = mentions(text) | mentions(text, fyi=True)
    unknown = sorted(n for n in named if n not in ("all", USER) and n not in live
                     and not any(addressed_to(m, f"@{n}") for m in live))
    unknown += sorted("#" + c for c in channel_mentions(text) | channel_mentions(text, fyi=True)
                      if c not in state.get("channels", {}))
    return {"wakes": wakes, "fyi": fyi, "to_user": author != USER and USER in named, "unknown": unknown}


def starts_a_turn(state: dict[str, Any], author: str, text: str, channel: str,
                   named: list[str]) -> bool:
    """Whether a post gives a live member a turn, so a daemon that has exited on an idle timeout has
    to be started for it: the members a post names (``delivery``'s ``wakes``), plus the workers that
    hear everything in their channels (``wake_mode == "any"``), which name nobody when they are woken.
    """
    if named:
        return True
    msg = {"agent": author, "text": text, "channel": channel}
    return any(m["role"] == "worker" and m["state"] != "killed" and wakes_for(n, m, msg)
               for n, m in state["members"].items())


def mark_read(swarm: Swarm, name: str, seq: int) -> None:
    """Move ``name``'s read cursor to ``seq``, never backwards.

    Reading the board is what advances it: whoever hands a member its posts, a tool call or a
    shell command, marks them read so the next read starts where this one stopped.
    """
    with swarm.edit() as state:
        member = state["members"].get(name)
        if member is not None and seq > member.get("last_read_seq", 0):
            member["last_read_seq"] = seq


def channel_of(msg: dict[str, Any]) -> str:
    return msg.get("channel") or MAIN


def visible(msg: dict[str, Any], channels: Iterable[str], everything: bool = False) -> bool:
    """Whether a member in ``channels`` sees ``msg`` in its own view of the board."""
    return everything or channel_of(msg) == MAIN or channel_of(msg) in set(channels)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        if os.name == "nt":
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def try_lock(path: Path):
    """Take an exclusive lock on ``path`` without waiting. Returns the open file
    (close it to release) or ``None`` if another process holds the lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    for attempt in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has the file open
            if attempt == 49:
                raise
            time.sleep(0.02)


class Swarm:
    def __init__(self, path: Path | str):
        self.dir = Path(path)
        self.board_path = self.dir / "board.jsonl"
        self.state_path = self.dir / "state.json"
        self.lock_path = self.dir / "lock"
        self.logs = self.dir / "logs"

    # ---- lifecycle -------------------------------------------------------

    @classmethod
    def create(cls, title: str, cwd: str, coordinator_backend: str | None = "") -> "Swarm":
        """A new, empty swarm. With ``coordinator_backend=None`` it has no coordinator: the
        user leads it from the board until a coordinator takes it over."""
        swarm_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        swarm = cls(swarms_root() / swarm_id)
        swarm.dir.mkdir(parents=True)
        swarm.logs.mkdir()
        swarm.board_path.touch()
        members = {} if coordinator_backend is None else {"coordinator": coordinator_member(coordinator_backend)}
        _write_json(swarm.state_path, {"id": swarm_id, "title": title, "cwd": cwd, "created": now(), "head": 0,
                                       "members": members})
        return swarm

    @classmethod
    def find(cls, swarm_id: str) -> "Swarm":
        """Resolve a full id, a unique id prefix, or a path."""
        candidate = Path(swarm_id).expanduser()
        if (candidate / "state.json").exists():
            return cls(candidate)
        root = swarms_root()
        exact = root / swarm_id
        if (exact / "state.json").exists():
            return cls(exact)
        matches = [p for p in root.glob(f"{swarm_id}*") if (p / "state.json").exists()] if root.exists() else []
        if len(matches) == 1:
            return cls(matches[0])
        if not matches:
            raise LookupError(f"no swarm matches {swarm_id!r}")
        raise LookupError(f"{swarm_id!r} matches several swarms: " + ", ".join(p.name for p in matches))

    @staticmethod
    def list_all() -> list[dict[str, Any]]:
        root = swarms_root()
        out = []
        if not root.exists():
            return out
        for path in sorted(root.iterdir(), reverse=True):
            try:
                state = json.loads((path / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            workers = {n: m for n, m in state["members"].items() if m["role"] == "worker"}
            live = [n for n, m in workers.items() if m["state"] in LIVE_STATES]
            busy = [n for n, m in workers.items() if m["state"] in ("starting", "working")]
            out.append({"id": state["id"], "title": state["title"], "cwd": state.get("cwd"),
                        "created": state["created"], "head": state["head"], "live_workers": live,
                        "working": busy, "workers": len(workers)})
        return out

    @property
    def id(self) -> str:
        return self.dir.name

    def trash(self) -> Path:
        """Move the swarm out of the list into ``$OPENSWARM_HOME/trash/``, where it can still be
        recovered by hand; swarms trashed more than ``TRASH_DAYS`` ago are deleted. Stop its
        daemon first: a running one would write into the moved folder."""
        bin_dir = home() / "trash"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for old in bin_dir.iterdir():
            with contextlib.suppress(OSError):
                if old.is_dir() and time.time() - old.stat().st_mtime > TRASH_DAYS * 86400:
                    shutil.rmtree(old, ignore_errors=True)
        target = bin_dir / self.id
        if target.exists():
            target = bin_dir / f"{self.id}-{int(time.time())}"
        shutil.move(str(self.dir), str(target))
        os.utime(target)
        return target

    # ---- state -----------------------------------------------------------

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        with _locked(self.lock_path):
            yield

    def read_state(self) -> dict[str, Any]:
        for _ in range(20):
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except (ValueError, PermissionError):
                time.sleep(0.05)  # a writer is mid-replace (Windows, or no atomic rename)
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    @contextlib.contextmanager
    def edit(self) -> Iterator[dict[str, Any]]:
        """Read-modify-write the state under the swarm lock."""
        with self.locked():
            state = self.read_state()
            yield state
            _write_json(self.state_path, state)

    def update_member(self, name: str, **fields: Any) -> None:
        with self.edit() as state:
            state["members"][name].update(fields)

    # ---- board -----------------------------------------------------------

    def post(self, agent: str, text: str, channel: str = MAIN) -> int:
        with self.edit() as state:
            return self.append(state, agent, text, channel)

    def append(self, state: dict[str, Any], agent: str, text: str, channel: str = MAIN) -> int:
        """Append a post; the caller holds ``edit()`` and passes its state."""
        seq = state["head"] + 1
        record = {"seq": seq, "agent": agent, "text": text, "time": now()}
        if channel != MAIN:
            record["channel"] = channel
        with open(self.board_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        state["head"] = seq
        member = state["members"].get(agent)
        if member is not None:
            member["last_post_seq"] = seq
            member["last_post_time"] = now()
        return seq

    def messages(self, since: int = 0) -> list[dict[str, Any]]:
        """Posts after ``since``. Reads only complete lines and skips any that
        do not parse, so a post being written (or a damaged line) is never fatal."""
        try:
            raw = self.board_path.read_bytes()
        except FileNotFoundError:
            return []
        out = []
        for line in raw[: raw.rfind(b"\n") + 1].splitlines():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("seq", 0) > since:
                out.append(msg)
        return out

def wakes_for(name: str, member: dict[str, Any], msg: dict[str, Any]) -> bool:
    """Whether ``msg`` calls on this worker to act: an @mention reaches it from any channel,
    and with ``wake_mode == "any"`` so does any other post in its view of the board.

    The one wake rule for a worker (the board tools have their own, which the caller steers
    with ``mentions_only``). Everything that decides whether a worker gets a turn asks it here,
    so a post cannot wake a worker in one path and be passed over in another.
    """
    if msg["agent"] == name:
        return False
    channels = member.get("channels", [])
    return addressed_to(name, msg["text"], channels) or (
        member.get("wake_mode") == "any" and visible(msg, channels))


def wake_trigger(name: str, member: dict[str, Any], messages: list[dict[str, Any]]) -> int | None:
    """The first post that should wake a parked worker, or ``None``.

    A worker wakes for a post that it has not read, that came after the point it
    parked on, that has not already woken it, and that ``wakes_for`` it.
    """
    floor = max(member.get("wait_since", 0), member.get("last_read_seq", 0), member.get("last_woken_seq", 0))
    for msg in messages:
        if msg["seq"] > floor and wakes_for(name, member, msg):
            return msg["seq"]
    return None


def about_to_wake(member: dict[str, Any]) -> bool:
    """Whether the park guard has already promised this worker its next turn: it is holding a
    post it never read, so it counts as a working member and the swarm is not idle even before
    the daemon starts it again."""
    return bool(member.get("park_wake")) and member.get("state") != "killed"
