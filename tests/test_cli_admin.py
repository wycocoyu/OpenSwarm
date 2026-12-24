"""The management verbs a host drives a swarm with: add, kill, stop, revive, models, new-swarm.

Each is thin over :mod:`openswarm.user`, so these tests exercise the CLI wiring against the same
functions the board uses. No real daemon or agent CLI is ever started: the autouse conftest
fixture stubs ``ensure_daemon``; the env fixture here makes every harness look installed and
sets ``OPENSWARM_MODEL_TIMEOUT=0`` so ``models`` returns rows without probing any CLI.
"""

import json
import os

import pytest

from openswarm import cli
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


def user_led():
    """A swarm the user leads (no coordinator), as ``new-swarm`` would make one."""
    return Swarm.create("cli admin", os.getcwd(), coordinator_backend=None)


def test_add_then_status_shows_the_worker(env, capsys):
    swarm = user_led()
    cli.main(["add", swarm.id, "--backend", "claude", "--name", "w", "--brief", "do the thing"])
    capsys.readouterr()
    cli.main(["status", "--json", swarm.id])
    rows = {m["name"]: m for m in json.loads(capsys.readouterr().out)["members"]}
    assert rows["w"]["role"] == "worker" and rows["w"]["backend"] == "claude"
    assert rows["w"]["state"] == "starting", "a brief starts the worker on it"


def test_add_without_a_swarm_id_names_the_flag(env):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["add", "--name", "w", "--brief", "hi"])
    message = str(excinfo.value)
    assert "--new" in message and "swarm" in message, message


def test_kill_then_revive_brings_it_back(env, capsys):
    swarm = user_led()
    cli.main(["add", swarm.id, "--backend", "claude", "--name", "w", "--brief", "work"])
    capsys.readouterr()
    cli.main(["kill", swarm.id, "--name", "w", "--json"])
    assert json.loads(capsys.readouterr().out)["ended"] == ["w"]
    assert swarm.read_state()["members"]["w"]["state"] == "killed"
    cli.main(["revive", swarm.id, "--name", "w", "--json"])
    assert json.loads(capsys.readouterr().out)["revived"] == ["w"]
    assert swarm.read_state()["members"]["w"]["state"] == "waiting"


def test_models_returns_rows_without_raising(env, capsys):
    cli.main(["models", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert isinstance(rows, list) and rows
    assert {row["backend"] for row in rows} == set(BACKENDS)


def test_new_swarm_is_leaderless_and_json_parses(env, capsys, tmp_path):
    cli.main(["new-swarm", "--title", "Solo job", "--folder", str(tmp_path), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["title"] == "Solo job" and out["workers"] == []
    assert "coordinator" not in Swarm.find(out["swarm_id"]).read_state()["members"]


def test_json_verbs_all_parse(env, capsys):
    swarm = user_led()
    for argv in (["add", swarm.id, "--backend", "claude", "--name", "w", "--brief", "go", "--json"],
                 ["stop", swarm.id, "--name", "w", "--json"],
                 ["kill", swarm.id, "--name", "all", "--json"]):
        cli.main(argv)
        assert isinstance(json.loads(capsys.readouterr().out), dict), argv


def test_resume_installs_a_coordinator_identity(env, capsys):
    swarm = user_led()
    assert "coordinator" not in swarm.read_state()["members"]
    cli.main(["resume", swarm.id, "--backend", "claude", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["joined"] is True and out["swarm_id"] == swarm.id
    assert swarm.read_state()["members"]["coordinator"]["role"] == "coordinator"
    cli.main(["resume", swarm.id, "--json"])  # already led: reports it, does not error
    assert json.loads(capsys.readouterr().out)["joined"] is False


def test_resume_reattaches_user_parented_workers(env, capsys):
    swarm = user_led()
    cli.main(["add", swarm.id, "--backend", "claude", "--name", "w", "--brief", "report to me"])
    capsys.readouterr()
    assert swarm.read_state()["members"]["w"]["parent"] == "user"
    cli.main(["resume", swarm.id, "--backend", "claude"])
    capsys.readouterr()
    assert swarm.read_state()["members"]["w"]["parent"] == "", "the coordinator now owns the roster"
