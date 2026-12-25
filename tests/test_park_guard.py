"""The park guard: a member must not sit on a post that named it while its turn ran."""

import json

import pytest

from openswarm.daemon import PARK_WAKE_LIMIT, Daemon
from openswarm.store import Swarm, about_to_wake, wake_trigger, wakes_for

from test_core import FakeBackend, _add, _run_until
from test_server import call as tool_call


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    return tmp_path


# Its first turn reads the board and ends with a correction to it that it never saw; its second
# reads again and reports, so the guard owes it exactly one extra turn.
MID_TURN = """
import json, sys
from openswarm.store import Swarm
swarm = Swarm(sys.argv[1]); name = sys.argv[2]
with swarm.edit() as st:
    member = st["members"][name]
    member["last_read_seq"] = st["head"]
    if member.get("turns", 0) == 0:
        swarm.append(st, "coordinator", "@" + name + " your tests fail")
    else:
        swarm.append(st, name, "@coordinator [done] they pass now")
print(json.dumps({"ok": True, "session": "s-" + name}))
"""

# The same, except that the post landing mid-turn names nobody who has to act on it.
UNADDRESSED = """
import json, sys
from openswarm.store import Swarm
swarm = Swarm(sys.argv[1]); name = sys.argv[2]
with swarm.edit() as st:
    st["members"][name]["last_read_seq"] = st["head"]
    swarm.append(st, "coordinator", "@coordinator the suite is green")
print(json.dumps({"ok": True, "session": "s-" + name}))
"""

# A member that never reads the board, with three corrections fired off while its first turn runs:
# each continuation finds the next post written off by the wake check, so only the cap ends the chain.
NEVER_READS = """
import json, sys
from openswarm.store import Swarm
swarm = Swarm(sys.argv[1]); name = sys.argv[2]
with swarm.edit() as st:
    member = st["members"][name]
    if member.get("turns", 0) == 0:
        for n in (1, 2, 3):
            swarm.append(st, "coordinator", "@" + name + " fix round " + str(n))
    else:
        swarm.append(st, name, "@coordinator [done] round " + str(member["turns"]))
print(json.dumps({"ok": True, "session": "s-" + name}))
"""

QUIET = "import json, sys; print(json.dumps({'ok': True, 'session': 's'}))"


def test_a_post_left_unread_inside_a_turn_earns_one_more_turn(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(MID_TURN)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 2 and not daemon.turns)

    member = swarm.read_state()["members"]["w"]
    assert member["state"] == "waiting" and not member.get("park_wake") and member["park_wakes"] == 0
    assert [m["text"] for m in swarm.messages(1)] == ["@w your tests fail", "@coordinator [done] they pass now"]
    for _ in range(5):
        daemon.step()
    assert swarm.read_state()["members"]["w"]["turns"] == 2 and not daemon.turns
    assert len(swarm.messages(0)) == 3, "one extra turn, not a running commentary"


def test_a_post_that_names_nobody_earns_no_turn(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(UNADDRESSED)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)

    for _ in range(5):
        daemon.step()
    member = swarm.read_state()["members"]["w"]
    assert member["state"] == "waiting" and member["turns"] == 1 and not daemon.turns
    assert not member.get("park_wake") and member["park_wakes"] == 0
    assert len(swarm.messages(0)) == 2, "an unaddressed post wakes nobody"


def test_the_guard_stops_after_a_few_self_continuations(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(NEVER_READS)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 + PARK_WAKE_LIMIT and not daemon.turns)

    for _ in range(5):
        daemon.step()
    member = swarm.read_state()["members"]["w"]
    assert member["turns"] == 1 + PARK_WAKE_LIMIT and not daemon.turns
    assert member["state"] == "waiting" and not member.get("park_wake")
    assert member["park_wakes"] == PARK_WAKE_LIMIT
    assert wake_trigger("w", member, swarm.messages(0)) is None, "the extra turns were the guard's doing"
    assert len(swarm.messages(0)) == 4 + PARK_WAKE_LIMIT


def test_a_guard_wake_waits_its_place_at_the_slot_limit(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    for name in ("a", "b"):
        _add(swarm, name)
        swarm.update_member(name, state="waiting", park_wake=1, park_wakes=1)
    daemon = Daemon(swarm, {"fake": FakeBackend(QUIET)})
    daemon.max_parallel = 1
    daemon.step()
    assert list(daemon.turns) == ["a"], "a member holding a park wake takes a normal slot"
    members = swarm.read_state()["members"]
    assert members["a"]["state"] == "working" and members["b"]["state"] == "waiting"
    for name in list(daemon.turns):
        swarm.update_member(name, state="killed")
    _run_until(daemon, lambda s: "b" in daemon.turns)  # the freed slot goes to the queued wake
    swarm.update_member("b", state="killed")
    for _ in range(3):
        daemon.step()
    assert not daemon.turns


def test_a_killed_member_is_never_re_woken(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    swarm.update_member("w", state="waiting", park_wake=1, park_wakes=1)
    assert about_to_wake(swarm.read_state()["members"]["w"]), "a pending wake keeps it a working member"

    swarm.update_member("w", state="killed")
    daemon = Daemon(swarm, {"fake": FakeBackend(MID_TURN)})
    for _ in range(5):
        daemon.step()
    member = swarm.read_state()["members"]["w"]
    assert not daemon.turns and member["turns"] == 0 and member["state"] == "killed"
    assert not member.get("park_wake") and not about_to_wake(member)
    assert len(swarm.messages(0)) == 1, "the guard posts nothing for a member that is gone"


def test_a_member_holding_a_park_wake_is_not_idle():
    assert about_to_wake({"state": "waiting", "park_wake": 4})
    assert not about_to_wake({"state": "waiting"})
    assert not about_to_wake({"state": "killed", "park_wake": 4})


def test_the_coordinator_is_not_told_the_swarm_is_idle_while_a_wake_is_pending(tmp_path, monkeypatch):
    import openswarm.server as server_mod
    from openswarm.harnesses import BACKENDS

    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWARM_BACKEND", "claude")
    for key in ("OPENSWARM_DIR", "OPENSWARM_MEMBER"):
        monkeypatch.delenv(key, raising=False)
    for backend in BACKENDS.values():
        monkeypatch.setattr(backend, "available", lambda: True)
    monkeypatch.setattr(server_mod, "IDLE_CONFIRM_SECONDS", 0.1)
    coord = server_mod.build_server()
    made = tool_call(coord, "swarm", action="add", title="t", name="w", brief="x")
    swarm = Swarm.find(made["swarm_id"])
    swarm.update_member("w", state="waiting", park_wake=1, park_wakes=1)
    assert tool_call(coord, "swarm_wait", since=1, timeout=1)["status"].startswith("[timeout]")

    swarm.update_member("w", park_wake=None)
    assert tool_call(coord, "swarm_wait", since=1, timeout=1)["status"].startswith("[idle]")


def test_a_pending_wake_keeps_the_daemon_from_exiting(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    swarm.update_member("w", state="waiting")
    daemon = Daemon(swarm, {"fake": FakeBackend(MID_TURN)})
    assert not daemon.pending()
    swarm.update_member("w", state="waiting", park_wake=1)
    assert daemon.pending(), "a member the guard owes a turn is not done with the swarm"


# A worker that never reads the board, ringed three times while its first turn runs. Which of those
# posts it is owed next depends on the channel it came from and on its wake mode.
RINGS = """
import json, sys
from openswarm.store import Swarm
swarm = Swarm(sys.argv[1]); name = sys.argv[2]
with swarm.edit() as st:
    member = st["members"][name]
    if member.get("turns", 0) == 0:
        for n in (1, 2, 3):
            swarm.append(st, "coordinator", __TEXT__, __CHANNEL__)
    else:
        swarm.append(st, name, "@coordinator [done] round " + str(member["turns"]))
print(json.dumps({"ok": True, "session": "s-" + name}))
"""


def _rings(text: str, channel: str) -> str:
    return RINGS.replace("__TEXT__", json.dumps(text)).replace("__CHANNEL__", json.dumps(channel))


def _parked_in(swarm, name, channels, wake_mode):
    """A worker that belongs to ``channels`` and wakes on ``wake_mode`` posts, channels and all."""
    _add(swarm, name)
    with swarm.edit() as st:
        st.setdefault("channels", {}).update({c: {"topic": ""} for c in channels})
        st["members"][name].update(channels=list(channels), wake_mode=wake_mode)


def test_a_mention_from_another_channel_earns_its_turns(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _parked_in(swarm, "w", ["ops"], "mentions")
    daemon = Daemon(swarm, {"fake": FakeBackend(_rings("@w fix round", "design"))})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 + PARK_WAKE_LIMIT and not daemon.turns)

    member = swarm.read_state()["members"]["w"]
    assert member["park_wakes"] == PARK_WAKE_LIMIT and not member.get("park_wake")
    assert wake_trigger("w", member, swarm.messages(0)) is None, "the extra turns were the guard's doing"
    named = [m for m in swarm.messages(1) if m["agent"] == "coordinator"]
    assert len(named) == 3 and all(m["channel"] == "design" for m in named)


def test_a_worker_that_hears_every_post_is_woken_by_one_that_names_nobody(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _parked_in(swarm, "w", ["ops"], "any")
    daemon = Daemon(swarm, {"fake": FakeBackend(_rings("the nightly run is red", "ops"))})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 + PARK_WAKE_LIMIT and not daemon.turns)
    assert swarm.read_state()["members"]["w"]["park_wakes"] == PARK_WAKE_LIMIT


def test_a_worker_that_hears_mentions_only_ignores_a_post_that_names_nobody(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _parked_in(swarm, "w", ["ops"], "mentions")
    daemon = Daemon(swarm, {"fake": FakeBackend(_rings("the nightly run is red", "ops"))})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    for _ in range(5):
        daemon.step()
    member = swarm.read_state()["members"]["w"]
    assert member["turns"] == 1 and member["state"] == "waiting"
    assert not member.get("park_wake") and member["park_wakes"] == 0


def test_hearing_every_post_stops_at_the_channels_a_worker_sees(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _parked_in(swarm, "w", ["ops"], "any")
    daemon = Daemon(swarm, {"fake": FakeBackend(_rings("a note for the others", "design"))})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    for _ in range(5):
        daemon.step()
    member = swarm.read_state()["members"]["w"]
    assert member["turns"] == 1 and not member.get("park_wake") and member["park_wakes"] == 0


def test_the_guard_holds_a_worker_for_the_posts_that_wake_it():
    mentions_only = {"channels": ["ops"], "wake_mode": "mentions"}
    hears_all = dict(mentions_only, wake_mode="any")
    named = {"seq": 2, "agent": "coordinator", "text": "@w go", "channel": "design"}
    note = {"seq": 2, "agent": "coordinator", "text": "a note", "channel": "ops"}
    hidden = {"seq": 2, "agent": "coordinator", "text": "a note", "channel": "design"}
    own = {"seq": 2, "agent": "w", "text": "@w talking to myself", "channel": "ops"}
    assert wakes_for("w", mentions_only, named), "a mention is not gated by the channel it came from"
    assert not wakes_for("w", mentions_only, note)
    assert wakes_for("w", hears_all, note)
    assert not wakes_for("w", hears_all, hidden), "any means every post in view, not every post there is"
    assert not wakes_for("w", hears_all, own)
