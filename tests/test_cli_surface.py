"""The management verbs only the agents' tools had, and the board verbs' named arguments.

Every test drives ``cli.main(argv)`` and reads the JSON it prints, so what is under test is the
wiring between the parser and :mod:`openswarm.user`, not a second copy of either. As in
``test_cli_admin``, no daemon and no real agent CLI is started.
"""

import json
import os

import pytest

from openswarm import cli, member, team, user
from openswarm.harnesses import BACKENDS
from openswarm.store import Swarm


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWARM_BACKEND", "claude")
    monkeypatch.setenv("OPENSWARM_MODEL_TIMEOUT", "0")
    for key in ("OPENSWARM_DIR", "OPENSWARM_MEMBER"):
        monkeypatch.delenv(key, raising=False)
    for be in BACKENDS.values():
        monkeypatch.setattr(be, "available", lambda: True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def staffed(*names):
    """A coordinator-led swarm with the parked workers called ``names``."""
    swarm = Swarm.create("cli surface", os.getcwd(), coordinator_backend="claude")
    names = names or ("w1",)
    team.add(swarm, list(names), [""] * len(names), team.setup(swarm.read_state(), "claude"), "coordinator")
    return swarm


def said(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_model_switches_one_worker_from_its_next_turn(env, capsys):
    swarm = staffed()
    cli.main(["model", swarm.id, "--name", "w1", "--model", "sonnet", "--effort", "high", "--json"])
    out = said(capsys)
    assert out["status"] == "switched" and out["names"] == ["w1"]
    assert (out["model"], out["effort"]) == ("sonnet", "high")
    assert swarm.read_state()["members"]["w1"]["model"] == "sonnet", "the roster, not just the reply"


def test_model_takes_a_group_or_all_but_never_the_coordinator(env, capsys):
    swarm = staffed("leg-1", "leg-2")
    cli.main(["model", swarm.id, "--name", "leg", "--model", "opus", "--json"])
    assert said(capsys)["names"] == ["leg-1", "leg-2"], "a name-N group switches together"
    cli.main(["model", swarm.id, "--name", "all", "--model", "sonnet", "--json"])
    assert said(capsys)["names"] == ["leg-1", "leg-2"]
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["model", swarm.id, "--name", "coordinator", "--model", "sonnet"])
    assert "no worker named" in str(excinfo.value)


def test_model_needs_something_to_switch(env):
    swarm = staffed()
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["model", swarm.id, "--name", "w1"])
    assert "--model and/or --effort" in str(excinfo.value)


def test_limits_shows_what_applies_then_changes_it(env, capsys):
    swarm = staffed()
    cli.main(["limits", swarm.id, "--name", "w1", "--json"])
    out = said(capsys)
    assert out["status"] == "current"
    assert set(out["limits"]["w1"]) == {"stall_minutes", "grace_minutes", "max_minutes"}
    cli.main(["limits", swarm.id, "--name", "w1", "--limits", '{"stall_minutes": 45}', "--json"])
    assert said(capsys)["limits"]["w1"]["stall_minutes"] == 45
    assert swarm.read_state()["members"]["w1"]["limits"] == {"stall_minutes": 45}


def test_limits_refuses_a_typo_and_an_argument_that_is_not_json(env):
    swarm = staffed()
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["limits", swarm.id, "--name", "w1", "--limits", '{"stall": 1}'])
    assert "unknown limit" in str(excinfo.value)
    with pytest.raises(SystemExit) as bad:
        cli.main(["limits", swarm.id, "--name", "w1", "--limits", "stall=1"])
    assert "JSON object" in str(bad.value)


def test_title_renames_the_swarm(env, capsys):
    swarm = staffed()
    cli.main(["title", swarm.id, "--title", "  parser   rewrite  ", "--json"])
    assert said(capsys)["title"] == "parser rewrite"
    assert Swarm.find(swarm.id).read_state()["title"] == "parser rewrite"
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["title", swarm.id, "--title", "   "])
    assert "needs a title" in str(excinfo.value)


def test_channel_create_subscribe_list_archive(env, capsys):
    swarm = staffed("w1", "w2")
    cli.main(["channel", swarm.id, "--op", "create", "--channel", "parser", "--topic", "the reader", "--json"])
    assert said(capsys) == {"status": "created", "channel": "parser"}
    cli.main(["channel", swarm.id, "--op", "subscribe", "--channel", "#parser", "--name", "all", "--json"])
    assert said(capsys)["names"] == ["w1", "w2"]
    cli.main(["channel", swarm.id, "--op", "list", "--json"])
    rows = {c["channel"]: c for c in said(capsys)["channels"]}
    assert rows["main"]["topic"] == "everyone"
    assert rows["parser"] == {"channel": "parser", "topic": "the reader", "creator": "user",
                              "archived": False, "subscribers": ["w1", "w2"]}
    cli.main(["channel", swarm.id, "--op", "unsubscribe", "--channel", "parser", "--name", "w2", "--json"])
    assert said(capsys)["names"] == ["w2"]
    assert swarm.read_state()["members"]["w2"]["channels"] == []
    cli.main(["channel", swarm.id, "--op", "archive", "--channel", "parser", "--json"])
    assert said(capsys)["status"] == "archived"
    cli.main(["channel", swarm.id, "--op", "unsubscribe", "--channel", "parser", "--name", "w1", "--json"])
    assert said(capsys)["names"] == ["w1"]
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["channel", swarm.id, "--op", "subscribe", "--channel", "parser", "--name", "w1"])
    assert "archived" in str(excinfo.value)
    assert swarm.read_state()["members"]["w1"]["channels"] == [], "an archived channel stays closed"


def test_channel_names_a_real_op_and_an_existing_channel(env):
    swarm = staffed()
    with pytest.raises(SystemExit) as bad_op:
        cli.main(["channel", swarm.id, "--op", "delete", "--channel", "x"])
    assert "op must be one of" in str(bad_op.value)
    with pytest.raises(SystemExit) as missing:
        cli.main(["channel", swarm.id, "--op", "archive", "--channel", "nope"])
    assert "no channel" in str(missing.value)
    with pytest.raises(SystemExit) as main:
        cli.main(["channel", swarm.id, "--op", "create", "--channel", "main"])
    assert "other than main" in str(main.value)


def test_list_json_and_ls_text_are_one_verb(env, capsys):
    swarm, other = staffed(), staffed("w2")
    cli.main(["list", "--json"])
    listed = said(capsys)["swarms"]
    assert {s["id"] for s in listed} == {swarm.id, other.id}
    assert all({"title", "head", "live_workers"} <= set(s) for s in listed)
    cli.main(["ls"])
    text = capsys.readouterr().out
    assert swarm.id in text and other.id in text


def test_guide_prints_the_guide_and_the_lessons_in_it(env, capsys):
    cli.main(["guide"])
    assert "OpenSwarm" in capsys.readouterr().out
    cli.main(["lessons", "keep a brief to one screen", "--json"])
    assert said(capsys)["status"] == "saved"
    cli.main(["guide", "--json"])
    assert "keep a brief to one screen" in said(capsys)["guide"]


def test_lessons_are_read_back_until_replaced(env, capsys):
    cli.main(["lessons", "--json"])
    assert said(capsys)["lessons"] == ""
    cli.main(["lessons", "one worker per file", "--json"])
    saved = said(capsys)
    assert saved["characters"] == len("one worker per file") and saved["path"].endswith("lessons.md")
    cli.main(["lessons", "always run the tests"])
    assert capsys.readouterr().out.startswith("saved")
    cli.main(["lessons"])
    assert capsys.readouterr().out == "always run the tests\n"


def test_lessons_refuse_an_overflow(env):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["lessons", "x" * 9000])
    assert "keep them under" in str(excinfo.value)


def test_post_names_its_swarm_even_when_the_text_starts_with_a_dash(env, capsys):
    swarm = staffed()
    base = swarm.read_state()["head"]
    cli.main(["post", "--swarm", swarm.id, "--json", "--", "- next step", "check the parser"])
    out = said(capsys)
    assert out["seq"] == base + 1 and out["channel"] == "main"
    assert swarm.messages(base)[-1]["text"] == "- next step check the parser"


def test_post_still_takes_the_swarm_as_an_argument(env, capsys):
    swarm = staffed()
    base = swarm.read_state()["head"]
    cli.main(["post", swarm.id, "the old form still works", "--json"])
    assert said(capsys)["seq"] == base + 1
    assert swarm.messages(base)[-1]["text"] == "the old form still works"


def test_a_verb_without_text_refuses_two_swarm_arguments(env):
    swarm, other = staffed(), staffed("w2")
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["read", other.id, "--json", "--swarm", swarm.id])
    assert "is not the swarm argument" in str(excinfo.value)


def test_read_seqs_returns_exactly_those_posts_and_leaves_the_cursor(env, capsys):
    swarm = staffed()
    base = swarm.read_state()["head"]
    swarm.post("coordinator", "@w1 first")
    swarm.post("coordinator", "@w1 second")
    cli.main(["read", swarm.id, "--as", "w1", "--seqs", str(base + 2), "--json"])
    assert [m["seq"] for m in said(capsys)["messages"]] == [base + 2]
    assert swarm.read_state()["members"]["w1"]["last_read_seq"] == base, "a cited post is not a read"
    cli.main(["read", swarm.id, "--as", "w1", "--json"])
    assert [m["seq"] for m in said(capsys)["messages"]] == [base + 1, base + 2]


def test_an_unnamed_post_still_starts_the_daemon_for_an_any_worker(env, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(user, "ensure_daemon", lambda swarm: started.append(swarm.id))
    monkeypatch.setattr(member, "ensure_daemon", lambda swarm: started.append(swarm.id))
    swarm = staffed()
    cli.main(["post", "--json", swarm.id, "a note that names nobody"])
    assert said(capsys)["wakes"] == [] and started == [], "a mentions-only worker is not woken by it"
    swarm.update_member("w1", wake_mode="any")
    cli.main(["post", "--json", swarm.id, "a note that names nobody"])
    assert said(capsys)["wakes"] == []
    assert started == [swarm.id], "the daemon has to come back for the worker that hears everything"


def test_one_word_after_two_dashes_is_still_the_message(env, capsys):
    """The shape a host sends: ``--swarm``, then the whole body as one token (no shell splitting)."""
    swarm = staffed()
    base = swarm.read_state()["head"]
    cli.main(["post", "--json", "--swarm", swarm.id, "--", "plain body"])
    assert said(capsys)["seq"] == base + 1
    assert swarm.messages(base)[-1]["text"] == "plain body"


def test_a_second_swarm_word_warns_but_stays_in_the_text(env, capsys):
    swarm, other = staffed(), staffed("w2")
    base, other_base = swarm.read_state()["head"], other.read_state()["head"]
    cli.main(["post", "--json", "--swarm", swarm.id, other.id, "is the one that stalled"])
    printed = capsys.readouterr()
    assert json.loads(printed.out)["seq"] == base + 1
    assert swarm.messages(base)[-1]["text"] == f"{other.id} is the one that stalled"
    assert "is a swarm and --swarm already named one" in printed.err
    assert other.read_state()["head"] == other_base, "the swarm it names still got nothing"
    cli.main(["post", "--json", "--swarm", swarm.id, "a plain word", "stays quiet"])
    printed = capsys.readouterr()
    assert "already named one" not in printed.err, "words that are no swarm are not worth a warning"
    assert swarm.messages(base + 1)[-1]["text"] == "a plain word stays quiet"


def test_plan_is_written_then_read_back(env, capsys):
    swarm = staffed()
    cli.main(["plan", swarm.id, "--json"])
    assert said(capsys)["plan"] is None, "a swarm starts without a plan"
    body = json.dumps({"goal": "land the tool face", "tasks": {"w1": "verbs"},
                       "threads": [{"id": "cli", "title": "Tool face", "members": ["w1"]}]})
    cli.main(["plan", "--json", "--swarm", swarm.id, "--plan", body])
    saved = said(capsys)
    assert saved["status"] == "planned" and saved["tasks"] == 1 and saved["threads"] == 1
    assert not saved["warnings"], saved["warnings"]
    cli.main(["plan", swarm.id, "--json"])
    read = said(capsys)["plan"]
    assert read["tasks"]["w1"]["title"] == "verbs" and read["goal"]["title"] == "land the tool face"
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["plan", swarm.id, "--plan", "not json"])
    assert "must be a JSON object" in str(excinfo.value)


def test_a_plan_that_misses_a_live_worker_says_so_when_read_back(env, capsys):
    """The CLI reads a plan with the members in hand, so a host cannot save a plan the board
    complains about and then see the command line report it clean."""
    swarm = staffed("w1", "w2")
    body = json.dumps({"goal": "land the tool face", "tasks": {"w1": "verbs"}})
    cli.main(["plan", "--json", "--swarm", swarm.id, "--plan", body])
    written = said(capsys)
    assert any("w2 is live with no task" in note for note in written["warnings"]), written["warnings"]
    cli.main(["plan", swarm.id, "--json"])
    read = said(capsys)
    assert any("w2 is live with no task" in note for note in read["warnings"]), read["warnings"]
