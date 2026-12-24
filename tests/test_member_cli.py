"""The shell face of the board: identity, posting, reading, waiting, and the CLI on top."""

import json
import os

import pytest

from openswarm import cli, member, team
from openswarm.harnesses import BACKENDS
from openswarm.store import Swarm, delivery, mark_read


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWARM_BACKEND", "claude")
    for key in ("OPENSWARM_DIR", "OPENSWARM_MEMBER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(member, "ensure_daemon", lambda swarm: None)
    for be in BACKENDS.values():
        monkeypatch.setattr(be, "available", lambda: True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def joined(*names):
    """A swarm with the coordinator and parked workers called ``names``."""
    swarm = Swarm.create("cli swarm", os.getcwd(), coordinator_backend="claude")
    team.add(swarm, list(names), [""] * len(names), team.setup(swarm.read_state(), "claude"), "coordinator")
    return swarm


def test_identity_comes_from_the_environment(env, monkeypatch):
    swarm = joined("w")
    monkeypatch.setenv("OPENSWARM_DIR", str(swarm.dir))
    monkeypatch.setenv("OPENSWARM_MEMBER", "w")
    found, who = member.resolve()
    assert found.id == swarm.id and who == "w"
    # an explicit name wins over the environment, and an explicit swarm over both
    other = joined("v")
    found, who = member.resolve(other.id, "v")
    assert found.id == other.id and who == "v"


def test_a_member_post_wakes_the_same_members_as_the_board_tools(env):
    swarm = joined("w", "peer")
    tool = delivery(swarm.read_state(), "w", "@peer take a look")
    out = member.post(swarm, "w", "@peer take a look")
    assert out["wakes"] == tool["wakes"] == ["peer"]
    assert out["seq"] == swarm.read_state()["head"] and out["channel"] == "main"


def test_post_refuses_a_name_that_is_not_on_the_roster(env):
    swarm = joined("w")
    with pytest.raises(LookupError):
        member.post(swarm, "ghost", "@w hello")


def test_read_returns_the_unseen_posts_and_moves_the_cursor(env):
    swarm = joined("w")
    base = swarm.read_state()["head"]  # joining posts a notice, so numbers start above it
    swarm.post("coordinator", "@w first", "main")
    swarm.post("coordinator", "@w second", "main")
    out = member.read(swarm, "w")
    assert [m["seq"] for m in out["messages"]] == [base + 1, base + 2]
    assert out["you_have_read"] == base + 2
    assert member.read(swarm, "w")["messages"] == [], "a second read sees nothing new"


def test_wait_returns_the_post_that_names_the_member(env):
    swarm = joined("w", "peer")
    base = swarm.read_state()["head"]
    member.post(swarm, "peer", "@w your slice needs a rename")
    out = member.wait(swarm, "w", base, timeout=2)
    assert out["status"] == "posts for you"
    assert [m["seq"] for m in out["messages"]] == [base + 1]
    assert out["you_have_read"] == base + 1


def test_wait_reports_idle_when_nobody_else_can_post(env):
    swarm = joined("w", "peer")
    out = member.wait(swarm, "w", 0, timeout=2)
    assert out["status"] == "[idle]", out
    assert out["note"].startswith("nobody is working")


def test_wait_times_out_while_a_worker_is_still_live(env):
    swarm = joined("w", "peer")
    swarm.update_member("peer", state="working")
    out = member.wait(swarm, "w", 0, timeout=1)
    assert out["status"] == "[timeout]", out


def test_mark_read_never_moves_the_cursor_backwards(env):
    swarm = joined("w")
    mark_read(swarm, "w", 9)
    mark_read(swarm, "w", 3)
    assert swarm.read_state()["members"]["w"]["last_read_seq"] == 9


def test_status_lists_members_and_positions(env):
    swarm = joined("w")
    out = member.status_payload(swarm)
    assert out["swarm_id"] == swarm.id and out["title"] == "cli swarm"
    rows = {m["name"]: m for m in out["members"]}
    assert rows["coordinator"]["role"] == "coordinator"
    assert rows["w"]["state"] == "waiting" and rows["w"]["backend"] == "claude"
    assert "watch" in out and "board" in out


def test_the_cli_speaks_as_the_environment_member(env, monkeypatch, capsys):
    swarm = joined("w")
    base = swarm.read_state()["head"]
    monkeypatch.setenv("OPENSWARM_DIR", str(swarm.dir))
    monkeypatch.setenv("OPENSWARM_MEMBER", "w")
    cli.main(["post", "--json", "@coordinator [done] my slice is green"])
    out = json.loads(capsys.readouterr().out)
    assert out["as"] == "w" and out["seq"] == base + 1 and out["wakes"] == ["coordinator"]
    cli.main(["status", "--json", swarm.id])
    listed = json.loads(capsys.readouterr().out)
    assert {m["name"] for m in listed["members"]} == {"coordinator", "w"}
    cli.main(["read", swarm.id, "--as", "w"])
    text = capsys.readouterr().out
    assert f"#{base + 1} [w] @coordinator [done]" in text and f"you have read #{base + 1}" in text


def test_the_cli_without_a_member_still_posts_as_the_user(env, capsys):
    swarm = joined("w")
    base = swarm.read_state()["head"]
    cli.main(["post", swarm.id, "@w the user says hello"])
    text = capsys.readouterr().out
    assert f"posted #{base + 1}" in text and "as user" not in text and "wakes: w" in text
    assert swarm.read_state()["members"]["w"]["last_post_seq"] == 0
