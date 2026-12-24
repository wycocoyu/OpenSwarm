import os
import json
import subprocess
import sys
import time

import pytest

from openswarm.harnesses import (PROMPT_ARG, AgyBackend, Backend, ClaudeBackend, CodexBackend, DshBackend, Launch,
                                  TurnResult, is_quota_error)
from openswarm.daemon import Daemon
from openswarm.store import Swarm, addressed_to, mentions, wake_trigger
from openswarm.windows_cpu import _children


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    return tmp_path


def test_mentions_and_addressing():
    assert mentions("@parser fix #3, cc @all. mail a@b.com") == {"parser", "all"}
    assert mentions("我认为你这版的摘要太长了@neon") == {"neon"} and mentions("（@neon）看一下") == {"neon"}
    assert mentions("a@b.com x_@y 1@z") == set()
    assert addressed_to("parser", "@Parser please")
    assert addressed_to("tester-2", "@tester run the suite")
    assert not addressed_to("parser", "@parser-ng go")
    assert not addressed_to("parser", "see parser output")


def test_fyi_mentions_inform_without_waking():
    text = "@w-exp split the long sentences in #23. FYI: @coordinator, @style、@tester / @#ops"
    assert mentions(text) == {"w-exp"}
    assert mentions(text, fyi=True) == {"coordinator", "style", "tester"}
    assert not addressed_to("style", text) and addressed_to("style", text, fyi=True)
    assert not addressed_to("tester-2", text) and addressed_to("tester-2", text, fyi=True)
    assert addressed_to("lexer", text, ["ops"], fyi=True) and not addressed_to("lexer", text, ["ops"])
    # only the mentions right after "fyi" inform; a later one, or one also called to act, wakes
    assert mentions("fyi @a, then @b please check") == {"b"}
    assert addressed_to("a", "fyi @a. @a also fix it")
    assert mentions("prefyi @x") == {"x"} and mentions("fyi me @x") == {"x"}

    member = {"wake_mode": "mentions", "wait_since": 0, "last_read_seq": 0, "last_woken_seq": 0}
    board = [{"seq": 1, "agent": "coordinator", "text": "@other go. fyi @w"}]
    assert wake_trigger("w", member, board) is None
    assert wake_trigger("w", member, board + [{"seq": 2, "agent": "other", "text": "@w your turn"}]) == 2


def test_board_append_and_read(tmp_path):
    swarm = Swarm.create("Demo task", cwd=str(tmp_path))
    assert swarm.post("coordinator", "hello") == 1
    assert swarm.post("coordinator", "@all world") == 2
    assert [m["seq"] for m in swarm.messages(1)] == [2]
    assert Swarm.find(swarm.id[:15]).dir == swarm.dir
    assert Swarm.list_all()[0]["id"] == swarm.id


def test_wake_trigger_rules():
    member = {"wake_mode": "mentions", "wait_since": 0, "last_read_seq": 2, "last_woken_seq": 0}
    board = [
        {"seq": 1, "agent": "coordinator", "text": "@w brief"},
        {"seq": 3, "agent": "other", "text": "no mention"},
        {"seq": 4, "agent": "w", "text": "@w talking to myself"},
        {"seq": 5, "agent": "other", "text": "@w your turn"},
    ]
    assert wake_trigger("w", member, board) == 5
    assert wake_trigger("w", dict(member, last_woken_seq=5), board) is None
    assert wake_trigger("w", dict(member, wake_mode="any"), board) == 3


class FakeBackend(Backend):
    """Runs a tiny script that plays a worker: it posts and reports a session."""

    name = "fake"

    def __init__(self, script):
        self.script = script

    def available(self):
        return True

    def launch(self, member, server, swarm_dir):
        # Like real backends; an empty env breaks python.exe on Windows
        return Launch([sys.executable, "-c", self.script, str(swarm_dir), member["name"]], dict(os.environ))

    def parse(self, stdout, stderr, returncode):
        if not stdout.strip():
            return TurnResult(False, error=f"no output (exit {returncode})")
        try:
            data = json.loads(stdout.strip().splitlines()[-1])
        except ValueError:
            data = {}
        return TurnResult(bool(data.get("ok")), session=data.get("session"), final=data.get("final", ""),
                          error=data.get("error", ""))


WORKER = """
import json, sys
from openswarm.store import Swarm
swarm = Swarm(sys.argv[1]); name = sys.argv[2]
prompt = sys.stdin.read()
swarm.post(name, "@coordinator [done] got: " + prompt.splitlines()[0][:40])
print(json.dumps({"ok": True, "session": "s-" + name}))
"""

FAILING = """
import json
print(json.dumps({"ok": False, "error": "quota exhausted"}))
"""


def _add(swarm, name, backend="fake"):
    with swarm.edit() as st:
        seq = swarm.append(st, "coordinator", f"@{name} do the thing")
        st["members"][name] = {"role": "worker", "backend": backend, "model": "", "cwd": str(swarm.dir),
                               "state": "starting", "brief": "do the thing", "brief_seq": seq, "turns": 0,
                               "last_read_seq": seq, "last_woken_seq": seq, "wake_mode": "mentions",
                               "wait_since": 0}


def _run_until(daemon, predicate, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        daemon.step()
        if predicate(daemon.swarm.read_state()):
            return
        time.sleep(0.1)
    raise AssertionError("condition not reached")


def test_daemon_runs_first_turn_then_wakes_on_mention(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(WORKER)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    member = swarm.read_state()["members"]["w"]
    assert member["state"] == "waiting" and member["session"] == "s-w" and member["session_ready"]
    assert "[done]" in swarm.messages(0)[-1]["text"]

    daemon.step()
    assert not daemon.turns, "a parked worker must not wake for posts that do not mention it"
    swarm.post("coordinator", "@w again")
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 2 and not daemon.turns)
    assert "[openswarm] The board has new posts" in swarm.messages(0)[-1]["text"]


SILENT = """
import json
print(json.dumps({"ok": True, "session": "s1", "final": "I don't have access to the openswarm tools."}))
"""


def test_silent_turn_keeps_its_last_reply(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(SILENT)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    assert swarm.read_state()["members"]["w"]["last_reply"] == "I don't have access to the openswarm tools."
    daemon.backends["fake"] = FakeBackend(WORKER)   # the next turn posts: nothing to keep
    swarm.post("coordinator", "@w your tools work, try again")
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 2 and not daemon.turns)
    assert "last_reply" not in swarm.read_state()["members"]["w"]


def test_failed_turn_is_reported_and_brief_is_resent(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    backend = FakeBackend(FAILING)
    daemon = Daemon(swarm, {"fake": backend})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    last = swarm.messages(0)[-1]
    assert last["agent"] == "openswarm" and "quota exhausted" in last["text"]
    assert "@w" not in last["text"], "the error report must not wake the failed worker"

    backend.script = WORKER
    swarm.post("coordinator", "@w retry")
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 2 and not daemon.turns)
    assert "got: You are \"w\"" in swarm.messages(0)[-1]["text"], "a worker with no session gets its brief again"


def _failed_turn(swarm, script):
    """One turn of a worker whose harness answers with ``script``: its report post and its member."""
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(script)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    return swarm.messages(0)[-1]["text"], swarm.read_state()["members"]["w"]


QUOTA_FAILURE = """
import json
print(json.dumps({"ok": False, "error": "429 已达到 Token Plan 用量上限"}))
"""

CRASH_FAILURE = """
import json
print(json.dumps({"ok": False, "error": "bash: openswarm: command not found"}))
"""


def test_is_quota_error_reads_the_provider_wording():
    for text in ("HTTP 429 Too Many Requests", '{"error":{"type":"rate_limit_error"}}',
                 "insufficient_quota: You exceeded your current quota",
                 "You are out of its allowance and not asked again before tomorrow",
                 "429 已达到 Token Plan 用量上限", "本月剩余额度不足，请明天再来",
                 "QuotaExceeded: free tier exhausted"):
        assert is_quota_error(text), text
    for text in ("bash: openswarm: command not found",
                 'permission check failed for command "ls -la": user denied permission',
                 "no output (exit 1)", "Not logged in", "Unknown model gpt-6.3-astra",
                 "could not start: [Errno 2] port 4290 already in use", ""):
        assert not is_quota_error(text), text


def test_quota_failure_is_reported_as_quota(tmp_path):
    text, member = _failed_turn(Swarm.create("t", cwd=str(tmp_path)), QUOTA_FAILURE)
    assert "[quota]" in text and "[error]" not in text
    assert "用量上限" in text, "the provider's own words survive into the report"
    assert 'swarm{action:"model", name:"w", model:"..."}' in text and "will not restart on its own" in text
    assert "Ran on:" in text and "@w" not in text, "the report must not wake the worker that just failed"
    assert member["state"] == "waiting" and member["turns"] == 1 and "用量上限" in member["error"]


def test_any_other_failure_is_still_reported_as_error(tmp_path):
    text, member = _failed_turn(Swarm.create("t", cwd=str(tmp_path)), CRASH_FAILURE)
    assert "[error]" in text and "[quota]" not in text and 'swarm{action:"model"' not in text
    assert "command not found" in text and member["state"] == "waiting"


def test_kill_stops_a_running_turn(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend("import time; time.sleep(60)")})
    daemon.step()
    assert "w" in daemon.turns
    swarm.update_member("w", state="killed")
    daemon.step()
    assert "w" not in daemon.turns
    assert daemon.should_exit()


def test_backend_commands(tmp_path):
    server = {"command": "/py", "args": ["-m", "openswarm", "serve"], "env": {"OPENSWARM_DIR": "/d", "OPENSWARM_MEMBER": "w"}}
    member = {"name": "w", "cwd": str(tmp_path), "model": "", "session_ready": False}

    claude = ClaudeBackend().launch(member, server, tmp_path)
    assert "--session-id" in claude.argv and claude.member_updates["session"]
    resumed = ClaudeBackend().launch(dict(member, session_ready=True, session="abc"), server, tmp_path)
    assert resumed.argv[resumed.argv.index("--resume") + 1] == "abc"

    codex = CodexBackend().launch(dict(member, session_ready=True, session="t1"), server, tmp_path)
    assert codex.argv[-3:] == ["resume", "t1", "-"]
    assert 'mcp_servers.openswarm.env={OPENSWARM_DIR = "/d", OPENSWARM_MEMBER = "w"}' in codex.argv
    assert 'mcp_servers.openswarm.default_tools_approval_mode="approve"' in codex.argv
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    in_repo = CodexBackend().launch(member, server, tmp_path)
    assert in_repo.argv[in_repo.argv.index("--add-dir") + 1] == os.path.realpath(tmp_path / ".git")

    dsh = DshBackend().launch(dict(member, session_ready=True, session="session-1"), server, tmp_path)
    patch = json.loads((tmp_path / "dsh" / "w.cordis.yml").read_text())
    assert patch[0]["insert"][0]["config"]["serverName"] == "openswarm"
    assert dsh.argv[-3:] == ["--session-id", "session-1", "-"]


def test_agy_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_HOME", str(tmp_path / "gem"))
    monkeypatch.setenv("OPENSWARM_AGY_TOOLS", "tests,command(python3)")
    monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", "web")  # no `run`: single commands only
    server = {"command": sys.executable, "args": ["-m", "openswarm", "serve"], "env": {"OPENSWARM_DIR": "/d"}}
    member = {"name": "w", "cwd": str(tmp_path), "model": "gemini-x", "session_ready": True, "session": "conv-1"}
    launch = AgyBackend().launch(member, server, tmp_path)
    assert not launch.prompt_on_stdin and f"--print={PROMPT_ARG}" in launch.argv
    assert launch.argv[launch.argv.index("--conversation") + 1] == "conv-1"
    allow = json.loads(launch.argv[launch.argv.index("--settings") + 1])["permissions"]["allow"]
    assert "mcp(openswarm/*)" in allow and f"write_file({tmp_path})" in allow
    assert "command(git commit)" in allow and "command(pytest)" in allow and "command(python3)" in allow
    # the MCP entry is registered once, without swarm settings, and an existing one is kept
    config = tmp_path / "gem" / "config" / "mcp_config.json"
    entry = json.loads(config.read_text())["mcpServers"]["openswarm"]
    assert entry == {"command": sys.executable, "args": ["-m", "openswarm", "serve"]}
    config.write_text(json.dumps({"mcpServers": {"openswarm": {"command": sys.executable, "args": ["x"]},
                                                 "other": {"command": "y"}}}))
    AgyBackend().launch(member, server, tmp_path)
    assert json.loads(config.read_text())["mcpServers"]["openswarm"]["args"] == ["x"]

    out = "\n".join(json.dumps(e) for e in [
        {"event": "init", "conversation_id": "c9", "init": {}},
        {"event": "result", "result": {"conversation_id": "c9", "status": "SUCCESS", "response": "done"}}])
    res = AgyBackend().parse(out, "", 0)
    assert res.ok and res.session == "c9" and res.final == "done"
    bad = AgyBackend().parse(out.replace("SUCCESS", "ERROR"), "", 0)
    assert not bad.ok and bad.session == "c9"
    # a refused command ends a headless agy turn silently: report it, with a hint
    refused = "\n".join(json.dumps(e) for e in [
        {"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "tool", "tool_info": {
            "error": {"message": 'permission check failed for command "ls -la": user denied permission'}}}},
        {"event": "result", "result": {"conversation_id": "c9", "status": "SUCCESS", "response": "",
                                       "denied_actions": [{"action": "command"}]}}])
    res = AgyBackend().parse(refused, "", 0)
    assert not res.ok and 'command "ls -la"' in res.error and "OPENSWARM_AGY_TOOLS" in AgyBackend().hint(res.error)
    assert "command(ls)" in AgyBackend.allowed("/w")


def test_worker_access(tmp_path, monkeypatch):
    """OPENSWARM_WORKER_ALLOW picks what every worker may do; each harness turns it into its own settings."""
    from openswarm.harnesses import worker_access
    from openswarm.harnesses.base import capabilities
    monkeypatch.delenv("OPENSWARM_WORKER_MODE", raising=False)
    monkeypatch.delenv("OPENSWARM_WORKER_ALLOW", raising=False)
    assert capabilities() == {"web", "run"} and worker_access() == "safe (web, run)"
    for raw, want in (("", set()), ("Web, bogus", {"web"}), ("run", {"run"})):
        monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", raw)
        assert capabilities() == want
    assert worker_access() == "safe (run)"

    subprocess.run(["git", "init", "-q", str(tmp_path / "main")], check=True)
    wt = tmp_path / "ws" / "fig"
    subprocess.run(["git", "-C", str(tmp_path / "main"), "commit", "-q", "--allow-empty", "-m", "init"], check=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                            GIT_COMMITTER_EMAIL="t@t"))
    subprocess.run(["git", "-C", str(tmp_path / "main"), "worktree", "add", "-q", "-b", "fig", str(wt)], check=True)
    server = {"command": "/py", "args": ["serve"], "env": {"OPENSWARM_DIR": "/d"}}
    member = {"name": "w", "cwd": str(wt), "shared_dirs": [str(tmp_path / "main")]}
    monkeypatch.setenv("GEMINI_HOME", str(tmp_path / "gem"))

    def claude():
        argv = ClaudeBackend().launch(member, server, tmp_path).argv
        settings = json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else None
        return argv, settings

    def option(argv, flag):
        return [argv[i + 1] for i, a in enumerate(argv) if a == flag]

    # the default: web and sandboxed commands everywhere
    monkeypatch.delenv("OPENSWARM_WORKER_ALLOW")
    argv, settings = claude()
    assert settings["sandbox"]["enabled"] and settings["sandbox"]["autoAllowBashIfSandboxed"]
    assert settings["sandbox"]["network"] == {"allowedDomains": ["*"]} and "WebFetch" in argv
    assert "Read(~/.ssh/**)" in settings["permissions"]["deny"]
    codex = CodexBackend().launch(member, server, tmp_path).argv
    assert "sandbox_workspace_write.network_access=true" in codex and 'web_search="live"' in codex
    agy = AgyBackend().launch(member, server, tmp_path).argv
    allow = json.loads(option(agy, "--settings")[0])["permissions"]["allow"]
    git_dir = os.path.realpath(tmp_path / "main" / ".git")
    assert "--sandbox" in agy and "command(*)" in allow and "--add-dir" not in agy
    assert f"write_file({git_dir})" in allow and f"read_file({tmp_path / 'main'})" in allow

    # commands but no web: the sandboxes stay offline
    monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", "run")
    argv, settings = claude()
    assert "network" not in settings["sandbox"] and "WebSearch" not in argv
    assert "sandbox_workspace_write.network_access=false" in CodexBackend().launch(member, server, tmp_path).argv

    # neither: edits and git only, as before
    monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", "")
    argv, settings = claude()
    assert "sandbox" not in settings and "Read(~/.ssh)" in settings["permissions"]["deny"]
    agy = AgyBackend().launch(member, server, tmp_path).argv
    allow = json.loads(option(agy, "--settings")[0])["permissions"]["allow"]
    assert "--sandbox" not in agy and "command(*)" not in allow and "command(git commit)" in allow

    monkeypatch.setenv("OPENSWARM_WORKER_MODE", "full")
    argv, settings = claude()
    assert settings is None and "bypassPermissions" in argv and worker_access() == "full"


def test_backend_parsers():
    ok = ClaudeBackend().parse('{"type":"result","is_error":false,"result":"hi","session_id":"x"}', "", 0)
    assert ok.ok and ok.session == "x"
    bad = ClaudeBackend().parse('{"type":"result","is_error":true,"result":"Not logged in","session_id":"x"}', "", 1)
    assert not bad.ok and "Not logged in" in bad.error

    codex_out = "\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "th"},
        {"type": "item.completed", "item": {"id": "1", "type": "agent_message", "text": "done"}},
        {"type": "turn.completed", "usage": {}},
    ])
    res = CodexBackend().parse(codex_out, "", 0)
    assert res.ok and res.session == "th" and res.final == "done"

    dsh_out = "\n".join(json.dumps(e) for e in [
        {"type": "session", "sessionId": "session-9", "cwd": "/x"},
        {"type": "status", "phase": "turn_end", "reason": "max_steps"},
        {"type": "final", "text": "partial"},
    ])
    res = DshBackend().parse(dsh_out, "", 1)
    assert not res.ok and res.session == "session-9" and "max_steps" in res.error


def test_failed_turn_does_not_wake_itself_in_any_mode(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    swarm.update_member("w", wake_mode="any", session_ready=True, session="s", state="waiting", interrupted=True)
    daemon = Daemon(swarm, {"fake": FakeBackend(FAILING)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    for _ in range(5):
        daemon.step()
    assert not daemon.turns and swarm.read_state()["members"]["w"]["turns"] == 1


def test_kill_during_a_turn_is_not_overwritten(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(WORKER)})
    daemon.step()
    swarm.update_member("w", state="killed")
    turn = daemon.turns["w"]
    turn.proc.wait()
    daemon.finish("w", turn)
    assert swarm.read_state()["members"]["w"]["state"] == "killed"


def test_board_skips_damaged_and_partial_lines(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    swarm.post("coordinator", "first")
    with open(swarm.board_path, "ab") as fh:
        fh.write(b"{not json}\n")
        fh.write('{"seq": 9, "agent": "x", "text": "half \u00e9'.encode())
    assert [m["text"] for m in swarm.messages(0)] == ["first"]


def test_dsh_model_overlay_and_git_dir(tmp_path):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "a").write_text("a")
    subprocess.run(git + ["add", "."], cwd=repo, check=True)
    subprocess.run(git + ["commit", "-qm", "init"], cwd=repo, check=True)
    subprocess.run(["git", "worktree", "add", "-q", "-b", "w", str(tmp_path / "wt")], cwd=repo, check=True)
    server = {"command": "/py", "args": [], "env": {}}
    member = {"name": "w", "cwd": str(tmp_path / "wt"), "model": "provider-a/model-x", "session_ready": False}
    launch = DshBackend().launch(member, server, tmp_path)
    layers = json.loads((tmp_path / "dsh" / "w.cordis.yml").read_text())
    assert {"id": "credentials", "disabled": False} in layers, "headless dsh must see the keys saved in dsh"
    assert {"id": "agent-default-model", "config": {"provider": "provider-a", "model": "model-x"}} in layers
    added = launch.argv[launch.argv.index("--add-dir") + 1]
    assert added == str((repo / ".git").resolve())
    # newer Codex keeps any .git folder read-only, but not the folders inside it
    codex = CodexBackend().launch(member, server, tmp_path).argv
    dirs = {codex[i + 1] for i, a in enumerate(codex) if a == "--add-dir"}
    git_dir = (repo / ".git").resolve()
    assert {str(git_dir / "worktrees" / "wt"), str(git_dir / "objects"), str(git_dir / "refs")} <= dirs
    with pytest.raises(ValueError):
        DshBackend.split_model("no-provider")


def test_claude_tools_presets(monkeypatch):
    from openswarm.harnesses.claude import safe_tools as claude_safe_tools
    monkeypatch.delenv("OPENSWARM_CLAUDE_TOOLS", raising=False)
    base = claude_safe_tools()
    assert "mcp__openswarm" in base and "Bash(git commit:*)" in base and "Bash(pytest:*)" not in base
    monkeypatch.setenv("OPENSWARM_CLAUDE_TOOLS", "tests, Bash(./run.sh:*)")
    tools = claude_safe_tools()
    assert "Bash(pytest:*)" in tools and "Bash(python3 -m doctest:*)" in tools and "Bash(./run.sh:*)" in tools


QUIET = "import time; time.sleep(60)"                     # a stuck turn: no output, no CPU
PRINTING = "import time\nfor i in range(600):\n    print(i, flush=True); time.sleep(0.2)"  # long and busy
SPINNING = "import time\nend = time.time() + 60\nwhile time.time() < end: pass"            # busy, prints nothing


def _limits(swarm, name, **values):
    with swarm.edit() as st:
        st["members"][name]["limits"] = values


def test_quiet_turn_is_warned_then_stopped(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    _limits(swarm, "w", stall_minutes=1 / 60, grace_minutes=1 / 60)  # one second each
    daemon = Daemon(swarm, {"fake": FakeBackend(QUIET)})
    daemon.step()
    proc = daemon.turns["w"].proc
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    assert proc.poll() is not None
    posts = [m["text"] for m in swarm.messages(0) if m["agent"] == "openswarm"]
    assert "[stalled] w has shown no output and no CPU use" in posts[0] and posts[0].startswith("@coordinator")
    assert "[error]" in posts[1] and "no output and no CPU use" in posts[1] and "limits" in posts[1]
    member = swarm.read_state()["members"]["w"]
    assert member["state"] == "waiting" and member.get("stalled_since") is None


class HeartbeatBackend(FakeBackend):
    def is_heartbeat(self, event):
        return event.get("heartbeat") is True


def test_heartbeats_are_not_progress(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    _limits(swarm, "w", stall_minutes=2 / 60, grace_minutes=1 / 60)
    beats = "import time\nfor i in range(300):\n    print('{\"heartbeat\": true}', flush=True); time.sleep(0.2)"
    daemon = Daemon(swarm, {"fake": HeartbeatBackend(beats)})
    daemon.step()
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    assert "no output and no CPU use" in swarm.read_state()["members"]["w"]["error"]


def test_busy_turns_are_not_stopped(tmp_path, monkeypatch):
    import openswarm.daemon as daemon_mod
    import openswarm.watchdog as watchdog_mod
    monkeypatch.setattr(watchdog_mod, "CPU_SAMPLE_SECONDS", 0.5)
    swarm = Swarm.create("t", cwd=str(tmp_path))
    for name in ("printer", "spinner"):
        _add(swarm, name)
        _limits(swarm, name, stall_minutes=2 / 60, grace_minutes=1 / 60)  # quiet for 2 s would be a stall
    backends = {"fake": FakeBackend(PRINTING), "spin": FakeBackend(SPINNING)}
    with swarm.edit() as st:
        st["members"]["spinner"]["backend"] = "spin"
    daemon = Daemon(swarm, backends)
    deadline = time.time() + 6
    while time.time() < deadline:
        daemon.step()
        time.sleep(0.1)
    assert set(daemon.turns) == {"printer", "spinner"}, "output or CPU use keeps a turn alive"
    assert not [m for m in swarm.messages(0) if m["agent"] == "openswarm"]
    for t in daemon.turns.values():
        daemon_mod._terminate(t.proc.pid, force=True)


def test_raising_limits_clears_a_warning_and_the_cap_still_applies(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    _limits(swarm, "w", stall_minutes=1 / 60, grace_minutes=3 / 60)
    daemon = Daemon(swarm, {"fake": FakeBackend(QUIET)})
    daemon.step()
    _run_until(daemon, lambda s: s["members"]["w"].get("stalled_since"))
    _limits(swarm, "w", stall_minutes=10, grace_minutes=10)  # the boss gives it room
    _run_until(daemon, lambda s: s["members"]["w"].get("stalled_since") is None)
    assert "w" in daemon.turns and daemon.turns["w"].stopped_at is None
    _limits(swarm, "w", max_minutes=1 / 60, stall_minutes=0)  # the cap stops even a busy turn
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    assert "max_minutes" in swarm.read_state()["members"]["w"]["error"]


def test_limits_resolution(monkeypatch):
    from openswarm import watchdog
    for var in list(watchdog.ENV.values()) + ["OPENSWARM_TURN_TIMEOUT"]:
        monkeypatch.delenv(var, raising=False)
    assert watchdog.effective() == watchdog.DEFAULTS
    monkeypatch.setenv("OPENSWARM_TURN_TIMEOUT", "7200")  # the older setting, in seconds
    monkeypatch.setenv("OPENSWARM_STALL_MINUTES", "30")
    assert watchdog.effective() == {"stall_minutes": 30, "grace_minutes": 10, "max_minutes": 120}
    assert watchdog.effective({"limits": {"stall_minutes": 45}})["stall_minutes"] == 45
    with pytest.raises(ValueError, match="unknown limit"):
        watchdog.clean({"stall": 3})
    with pytest.raises(ValueError):
        watchdog.clean({"max_minutes": -1})
    with pytest.raises(ValueError):
        watchdog.clean({"grace_minutes": 0})
    assert watchdog.clean({"max_minutes": 0, "stall_minutes": "15"}) == {"max_minutes": 0, "stall_minutes": 15}
    assert watchdog.span(45) == "45 s" and watchdog.span(600) == "10 min" and watchdog.span(7500) == "2 h 5 min"


def test_cpu_time_parsing():
    from openswarm.watchdog import cpu_seconds
    assert cpu_seconds("0:01.50") == 1.5
    assert cpu_seconds("01:02:03") == 3723
    assert cpu_seconds("2-00:00:01") == 172801


def test_parallel_turns_are_capped(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    for name in ("a", "b", "c"):
        _add(swarm, name)
    daemon = Daemon(swarm, {"fake": FakeBackend("import time; time.sleep(60)")})
    daemon.max_parallel = 2
    daemon.step()
    assert len(daemon.turns) == 2
    assert sum(m["state"] == "starting" for m in swarm.read_state()["members"].values()) == 1
    for name in list(daemon.turns):
        swarm.update_member(name, state="killed")
    daemon.step()
    daemon.step()
    assert list(daemon.turns) == ["c"]
    swarm.update_member("c", state="killed")
    daemon.step()


def _fake_claude(path, version):
    if os.name == "nt":  # a #!/bin/sh script is not executable on Windows
        path = path.with_suffix(".bat")
        path.write_text(f"@echo {version} (Claude Code)" + chr(10))
        return str(path)
    path.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
    path.chmod(0o755)
    return str(path)



def test_children_ignores_a_reused_parent_pid():
    # 30's parent pid 10 was reused by a process created after 30, so 30
    # is not its child; 11 was created after 10, and 12's parent is unknown.
    parents = {11: 10, 30: 10, 12: 99}
    created = {10: 100, 11: 110, 30: 50}
    assert _children(parents, created) == {10: [11], 99: [12]}


def test_claude_picks_the_newest_binary(tmp_path, monkeypatch):
    from openswarm.harnesses import base
    old = _fake_claude(tmp_path / "old", "2.1.284")
    new = _fake_claude(tmp_path / "new", "2.1.331")
    monkeypatch.setattr(base, "_VERSION_CACHE", {})
    monkeypatch.delenv("OPENSWARM_CLAUDE_BIN", raising=False)
    monkeypatch.setattr(ClaudeBackend, "candidates", staticmethod(lambda: [old, new]))
    assert ClaudeBackend.executable() == new
    monkeypatch.setenv("OPENSWARM_CLAUDE_BIN", old)
    assert ClaudeBackend.executable() == old, "an explicit choice wins over the newest"
    monkeypatch.setenv("OPENSWARM_CLAUDE_BIN", "/nonexistent/claude")
    assert ClaudeBackend.executable() == new
    monkeypatch.setattr(ClaudeBackend, "candidates", staticmethod(lambda: []))
    monkeypatch.delenv("OPENSWARM_CLAUDE_BIN")
    assert ClaudeBackend.executable() == "claude"
    assert "2.1.331" in ClaudeBackend().describe(new, {"model": "opus"})
    assert "too old" in ClaudeBackend().hint("Claude Code 2.1.284 does not support claude-sonnet-5-5")


def test_error_post_names_the_program(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    daemon = Daemon(swarm, {"fake": FakeBackend(FAILING)})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    text = swarm.messages(0)[-1]["text"]
    assert "Ran on:" in text and sys.executable in text and "turn started" in text


def test_harness_details_stay_in_their_modules():
    """Core modules know harnesses only through the Backend interface: no harness name,
    flag or env var outside ``openswarm/harnesses/`` (``compat.py`` documents client quirks)."""
    import re
    from pathlib import Path

    import openswarm
    root = Path(openswarm.__file__).parent
    core = [root / f"{m}.py" for m in ("daemon", "store", "web", "watch", "workspace", "cli", "server", "progress",
                                       "watchdog")]
    core.append(root / "static" / "board.html")
    pattern = re.compile(r"claude|codex|\bdsh\b|deepseek|\bagy\b|antigravity|gemini", re.I)
    leaks = [f"{p.name}:{i}: {line.strip()}" for p in core
             for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if pattern.search(line)]
    assert not leaks, "harness-specific code outside openswarm/harnesses:\n" + "\n".join(leaks)


def test_registry_and_harness_hooks(monkeypatch):
    from openswarm.harnesses import BACKENDS, HARNESSES, default_backend, labels
    assert set(BACKENDS) == {b.name for b in HARNESSES} and all(labels()[b.name] for b in HARNESSES)
    for key in list(os.environ):
        if key.startswith(("CLAUDECODE", "CODEX_", "OPENSWARM_BACKEND")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("CODEX_HOME", "/x")
    assert default_backend() == "codex", "the harness we run inside comes first"
    monkeypatch.setenv("OPENSWARM_BACKEND", "agy")
    assert default_backend() == "agy"
    with pytest.raises(ValueError):
        BACKENDS["dsh"].check_model("no-provider")
    BACKENDS["claude"].check_model("anything")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
    assert BACKENDS["claude"].coordinator_session() == "s-1" and BACKENDS["codex"].coordinator_session() is None


DSH_CONFIG = """\
# == @deepseek-ai/dsh-base, patched by cordis.patch.yml
- id: llm-pi-ai
  name: '@deepseek-ai/dsh-llm-pi-ai'
  config:
    providers:
      provider-a:
        apiKeyEnv: PROVIDER_A_KEY
        models:
          - id: model-x
            name: model-x
            input:
              - text
        compat:
          supportsStore: false
      provider-b:
        apiKeyEnv: PROVIDER_B_KEY
        models:
          - name: model-y
            input:
              - text
            id: model-y
- id: other
  config:
    models:
      - id: not-a-dsh-model
"""


def test_dsh_models_and_check(monkeypatch):
    from openswarm.harnesses import dsh
    assert dsh.parse_models(DSH_CONFIG) == ["provider-a/model-x", "provider-b/model-y"]
    monkeypatch.setattr(dsh, "_models_cache", (time.time(), ["provider-b/model-y"]))
    be = dsh.DshBackend()
    be.check_model("provider-b/model-y")
    with pytest.raises(ValueError, match="provider-b/model-y"):
        be.check_model("provider-a/model-y")  # a provider that exists, a model it does not have
    monkeypatch.setattr(dsh, "_models_cache", (time.time(), []))
    be.check_model("anything/goes")  # an unreadable config never blocks a worker
    assert "Save it in dsh" in be.hint("dsh: MISSING_CREDENTIAL: llm-pi-ai: no credential for provider route")
    assert "models" in be.hint('pi-ai provider "provider-a" has no configured model "x"')


def test_coordinator_waiting_and_unread():
    from openswarm.store import WAIT_BEAT, coordinator_waiting, unread_for_coordinator
    assert not coordinator_waiting({}) and not coordinator_waiting({"waiting_beat": None})
    assert coordinator_waiting({"waiting_beat": 1000.0}, at=1000.0 + WAIT_BEAT)
    assert not coordinator_waiting({"waiting_beat": 1000.0}, at=1000.0 + 4 * WAIT_BEAT)  # its server stopped
    board = [{"seq": 1, "agent": "coordinator", "text": "@w go"},
             {"seq": 2, "agent": "w", "text": "@coordinator [done]"},
             {"seq": 3, "agent": "w", "text": "progress note"},
             {"seq": 4, "agent": "v", "text": "@all heads up"},
             {"seq": 5, "agent": "v", "text": "fyi @coordinator"}]
    assert [m["seq"] for m in unread_for_coordinator({"last_read_seq": 0}, board)] == [2, 4]
    assert [m["seq"] for m in unread_for_coordinator({"last_read_seq": 2}, board)] == [4]


def test_cli_post_as_user(tmp_path, monkeypatch, capsys):
    from openswarm import cli, user
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(user, "ensure_daemon", lambda swarm: None)
    swarm = Swarm.create("Demo task", cwd=str(tmp_path))
    with swarm.edit() as state:
        state["members"]["w"] = {"role": "worker", "backend": "claude", "state": "waiting", "channels": []}
    cli.main(["post", swarm.id[:15], "@w", "add", "a", "test.", "fyi", "@coordinator"])
    assert capsys.readouterr().out.strip() == "posted #1 to #main; wakes: w; informs: coordinator"
    assert swarm.messages(0)[0] == {**swarm.messages(0)[0], "agent": "user", "text": "@w add a test. fyi @coordinator"}
    with pytest.raises(SystemExit, match="no channel"):
        cli.main(["post", swarm.id, "hi", "--channel", "nope"])


def test_effort_per_harness(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_HOME", str(tmp_path / "gem"))
    monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", "web")
    server = {"command": "/py", "args": [], "env": {}}
    member = {"name": "w", "cwd": str(tmp_path), "model": "", "session_ready": False}
    at = lambda cls, **kw: cls().launch(dict(member, **kw), server, tmp_path).argv  # noqa: E731

    argv = at(ClaudeBackend, model="m", effort="high")
    assert argv[argv.index("--effort") + 1] == "high" and "--effort" not in at(ClaudeBackend)
    argv = at(CodexBackend, model="m", effort="high")
    assert 'model_reasoning_effort="high"' in argv and argv[argv.index('model_reasoning_effort="high"') - 1] == "-c"
    assert not any("reasoning" in a for a in at(CodexBackend))

    at(DshBackend, model="p/m", effort="high")
    assert json.loads((tmp_path / "dsh" / "w.cordis.yml").read_text())[-1] == {
        "id": "agent-default-model", "config": {"provider": "p", "model": "m", "reasoningEffort": "high"}}
    with pytest.raises(ValueError, match="with effort"):
        DshBackend().check_effort("", "high")

    # agy: a suffixed model id already carries the effort
    argv = at(AgyBackend, model="gemini-x", effort="low")
    assert argv[argv.index("--effort") + 1] == "low"
    assert "--effort" not in at(AgyBackend, model="gemini-x-high", effort="high")
    assert "--effort" not in at(AgyBackend, model="gemini-x-high")
    assert at(AgyBackend, effort="low")[at(AgyBackend, effort="low").index("--effort") + 1] == "low"
    with pytest.raises(ValueError, match="conflict|already sets"):
        AgyBackend().check_effort("gemini-x-high", "low")
    AgyBackend().check_effort("gemini-x-high", "high")
    AgyBackend().check_effort("gemini-x", "high")

    assert all(be.effort_hint for be in (ClaudeBackend(), CodexBackend(), AgyBackend(), DshBackend()))
    assert "high" in ClaudeBackend().describe("claude", {"model": "m", "effort": "high"})


# ---- swarms the user leads from the board ---------------------------------------


def _user_swarm(tmp_path, brief=""):
    from openswarm import team
    swarm = Swarm.create("chat", cwd=str(tmp_path), coordinator_backend=None)
    team.add(swarm, ["w"], [brief], team.Setup("fake", cwd=str(tmp_path)), "user", "user")
    return swarm


def test_an_agent_without_a_brief_waits_for_the_user_and_its_answer_reaches_them(tmp_path):
    swarm = _user_swarm(tmp_path)
    state = swarm.read_state()
    assert "coordinator" not in state["members"]
    joined = swarm.messages(0)[-1]
    assert joined["agent"] == "openswarm" and "w joined" in joined["text"] and "@" not in joined["text"]
    daemon = Daemon(swarm, {"fake": FakeBackend(SILENT)})
    daemon.step()
    assert not daemon.turns, "without a brief it waits for the user's first post"

    swarm.post("user", "@w hello")
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    prompt = (swarm.logs / "w.001.prompt").read_text()
    assert "The user leads you directly" in prompt and "(none yet: read the board" in prompt
    reply = swarm.messages(0)[-1]
    assert reply["agent"] == "w" and reply["text"] == "@user I don't have access to the openswarm tools."
    assert "last_reply" not in swarm.read_state()["members"]["w"]


def test_a_silent_answer_to_the_user_is_posted_and_wakes_no_one(tmp_path):
    swarm = Swarm.create("t", cwd=str(tmp_path))
    _add(swarm, "w")
    _add(swarm, "v")
    script = 'import json; print(json.dumps({"ok": True, "session": "s", "final": "done, cc @v"}))'
    daemon = Daemon(swarm, {"fake": FakeBackend(script)})
    _run_until(daemon, lambda s: all(s["members"][k].get("turns") == 1 for k in "wv") and not daemon.turns)
    assert swarm.read_state()["members"]["w"]["last_reply"] == "done, cc @v", "the coordinator asked: kept for it"
    with swarm.edit() as st:
        st["channels"] = {"ops": {"topic": ""}}
        st["members"]["w"]["channels"] = ["ops"]
    swarm.post("user", "@w how is it going?", "ops")
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 2 and not daemon.turns)
    reply = swarm.messages(0)[-1]
    assert reply["agent"] == "w" and reply["text"].startswith("@user ") and mentions(reply["text"]) == {"user"}
    assert reply["channel"] == "ops", "the answer goes where the user asked"
    assert swarm.read_state()["members"]["w"]["last_reply"] == "done, cc @v", "its coordinator still gets it"
    daemon.step()
    assert not daemon.turns, "the posted answer must not wake anyone it mentions"


def test_the_user_stops_a_turn_and_the_conversation_is_kept(tmp_path):
    swarm = _user_swarm(tmp_path, brief="say hi")
    from openswarm import team
    backend = FakeBackend(WORKER)
    daemon = Daemon(swarm, {"fake": backend})
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    assert "say hi" in (swarm.logs / "w.001.prompt").read_text()
    assert swarm.messages(0)[-1]["agent"] == "w"

    backend.script = "import time; time.sleep(60)"
    swarm.post("user", "@w now something long")
    daemon.step()
    assert "w" in daemon.turns and team.stop(swarm, ["w"]) == ["w"]
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 2 and not daemon.turns)
    member = swarm.read_state()["members"]["w"]
    assert member["state"] == "waiting" and member["session_ready"] and not member["error"] and not member["stop"]
    note = swarm.messages(0)[-1]
    assert note["agent"] == "openswarm" and note["text"].startswith("[stopped]") and not mentions(note["text"])

    backend.script = WORKER
    swarm.post("user", "@w go on")
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 3 and not daemon.turns)
    assert (swarm.logs / "w.003.prompt").read_text().startswith("[openswarm] The board has new posts")
    assert team.stop(swarm, ["w"]) == [], "nothing to stop while it waits"


def test_notices_for_an_agent_the_user_leads_say_what_to_do_on_the_board(tmp_path):
    swarm = _user_swarm(tmp_path)
    daemon = Daemon(swarm, {"fake": FakeBackend(SILENT)})
    daemon.warn("w", swarm.read_state()["members"]["w"], "20m")
    text = swarm.messages(0)[-1]["text"]
    assert text.startswith("@user [stalled]") and "Stop it on the board" in text and "swarm{" not in text


def test_stop_daemon_waits_for_it_to_exit(tmp_path):
    from openswarm.daemon import daemon_running, stop_daemon
    swarm = Swarm.create("t", cwd=str(tmp_path))
    holder = subprocess.Popen([sys.executable, "-c", (
        "import os, sys, time\nfrom openswarm.store import try_lock\nfrom pathlib import Path\n"
        "d = Path(sys.argv[1]); lock = try_lock(d / 'daemon.lock')\n"
        "(d / 'daemon.pid').write_text(str(os.getpid())); time.sleep(60)"), str(swarm.dir)])
    try:
        deadline = time.time() + 10
        while not daemon_running(swarm) and time.time() < deadline:
            time.sleep(0.1)
        assert daemon_running(swarm)
        assert stop_daemon(swarm, timeout=10) and not daemon_running(swarm)
    finally:
        holder.kill()


def test_a_trashed_swarm_leaves_the_list_and_old_trash_is_purged(tmp_path):
    from openswarm.store import TRASH_DAYS, home
    old = home() / "trash" / "20200101-000000-aaaaaa"
    old.mkdir(parents=True)
    os.utime(old, (time.time() - (TRASH_DAYS + 1) * 86400,) * 2)
    swarm = Swarm.create("t", cwd=str(tmp_path))
    target = swarm.trash()
    assert target.parent == home() / "trash" and (target / "state.json").exists()
    assert not swarm.dir.exists() and Swarm.list_all() == [] and not old.exists()


def test_a_first_turn_the_user_stops_says_it_starts_over(tmp_path):
    from openswarm import team
    swarm = _user_swarm(tmp_path, brief="long job")
    daemon = Daemon(swarm, {"fake": FakeBackend("import time; time.sleep(60)")})
    daemon.step()
    team.stop(swarm, ["w"])
    _run_until(daemon, lambda s: s["members"]["w"].get("turns") == 1 and not daemon.turns)
    assert "no conversation yet" in swarm.messages(0)[-1]["text"]


def test_a_stopped_turn_left_by_a_dead_daemon_is_not_resumed(tmp_path):
    swarm = _user_swarm(tmp_path, brief="x")
    swarm.update_member("w", state="working", pid=None, stop=True)
    Daemon(swarm, {"fake": FakeBackend(SILENT)}).recover()
    member = swarm.read_state()["members"]["w"]
    assert member["state"] == "waiting" and not member["interrupted"] and not member["stop"]


def test_a_deleted_swarm_gets_no_daemon(tmp_path):
    from openswarm.daemon import Daemon as D
    swarm = Swarm.create("t", cwd=str(tmp_path))
    gone = Swarm(swarm.dir)
    swarm.trash()
    D(gone).run()
    assert not gone.dir.exists(), "a daemon for a deleted swarm must not recreate its folder"
