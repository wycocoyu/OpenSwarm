import json
import os
import sys

from openswarm.harnesses import PiBackend


def stream(*events):
    return "\n".join(json.dumps(e) for e in events)


def test_pi_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.delenv("OPENSWARM_WORKER_MODE", raising=False)
    monkeypatch.delenv("OPENSWARM_WORKER_ALLOW", raising=False)
    monkeypatch.delenv("OPENSWARM_PI_TOOLS", raising=False)
    server = {"command": sys.executable, "args": ["-m", "openswarm", "serve"], "env": {"OPENSWARM_DIR": "/d"}}
    member = {"name": "w", "cwd": str(tmp_path), "model": "magpie/qoder/efficient", "effort": "high",
              "session": "sess-9"}

    launch = PiBackend().launch(member, server, tmp_path)
    assert not launch.prompt_on_stdin and launch.argv[-1] == "{openswarm:prompt}"
    # pi keeps one conversation per worker, and its session id is chosen before the turn
    assert launch.argv[launch.argv.index("--session-id") + 1] == "sess-9"
    assert launch.argv[launch.argv.index("--model") + 1] == "magpie/qoder/efficient"
    assert launch.argv[launch.argv.index("--thinking") + 1] == "high"
    # the MCP bridge is a built-in extension: without it the board tools are gone
    assert launch.argv[launch.argv.index("-ne") + 1:launch.argv.index("-ne") + 4] == ["-e", "builtin:mcp", "--session-id"]
    # pi's MCP tools vanish behind an allowlist, so nothing limits the tools by default
    assert "--tools" not in launch.argv
    monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", "web")  # no `run`
    tight = PiBackend().launch(member, server, tmp_path)
    assert tight.argv[tight.argv.index("--exclude-tools") + 1] == "bash,powershell"

    # a first turn with no session yet still names one, so the retry resumes it
    fresh = PiBackend().launch({"name": "w", "cwd": str(tmp_path)}, server, tmp_path)
    assert fresh.argv[fresh.argv.index("--session-id") + 1]

    # a forked worker starts from another session's conversation, into its own new id
    forked = PiBackend().launch({"name": "w", "cwd": str(tmp_path), "fork_session": "src-7"}, server, tmp_path)
    assert forked.argv[forked.argv.index("--fork") + 1] == "src-7"
    assert forked.argv[forked.argv.index("--session-id") + 1]
    # once the worker has its own conversation the fork is done, and that session is used
    after = PiBackend().launch(dict(member, session_ready=True, fork_session="src-7"), server, tmp_path)
    assert "--fork" not in after.argv
    assert after.argv[after.argv.index("--session-id") + 1] == "sess-9"

    # the MCP entry is written once, exposed as direct tools, and an existing one is kept
    config = tmp_path / "pi" / "mcp.json"
    entry = json.loads(config.read_text())["mcpServers"]["openswarm"]
    assert entry["exposure"] == "direct" and entry["args"] == ["-m", "openswarm", "serve"]
    config.write_text(json.dumps({"mcpServers": {"openswarm": {"command": sys.executable, "args": ["x"]},
                                                 "other": {"command": "y"}}}))
    PiBackend().launch(member, server, tmp_path)
    again = json.loads(config.read_text())["mcpServers"]
    assert again["openswarm"]["args"] == ["x"] and "other" in again


def pi_server_env(tmp_path, monkeypatch):
    """pi's config file, in a temp agent dir, with no gate and no worker settings inherited."""
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.delenv("OPENSWARM_WORKER_MODE", raising=False)
    monkeypatch.delenv("OPENSWARM_WORKER_ALLOW", raising=False)
    monkeypatch.delenv("OPENSWARM_PI_MCP", raising=False)
    (tmp_path / "pi").mkdir(parents=True, exist_ok=True)
    return tmp_path / "pi" / "mcp.json"


def test_pi_mcp_entry_registered_when_the_gate_is_unset(tmp_path, monkeypatch):
    config = pi_server_env(tmp_path, monkeypatch)
    server = {"command": sys.executable, "args": ["-m", "openswarm", "serve"]}
    PiBackend.ensure_server(server)
    assert json.loads(config.read_text())["mcpServers"]["openswarm"] == {
        "command": sys.executable, "args": ["-m", "openswarm", "serve"], "exposure": "direct"}


def test_pi_mcp_entry_gate_writes_nothing(tmp_path, monkeypatch):
    config = pi_server_env(tmp_path, monkeypatch)
    server = {"command": sys.executable, "args": ["-m", "openswarm", "serve"]}
    monkeypatch.setenv("OPENSWARM_PI_MCP", "0")
    PiBackend.ensure_server(server)
    assert not config.exists()
    # the way it is really reached: starting a worker must not register the entry either
    PiBackend().launch({"name": "w", "cwd": str(tmp_path)}, server, tmp_path)
    assert not config.exists()


def test_pi_mcp_entry_gate_leaves_an_existing_entry_alone(tmp_path, monkeypatch):
    config = pi_server_env(tmp_path, monkeypatch)
    server = {"command": sys.executable, "args": ["-m", "openswarm", "serve"]}
    config.write_text(json.dumps({"mcpServers": {"openswarm": {"command": "gone", "args": ["x"]},
                                                 "other": {"command": "y"}}}))
    before = config.read_text()
    monkeypatch.setenv("OPENSWARM_PI_MCP", "0")
    PiBackend.ensure_server(server)
    assert config.read_text() == before


def test_pi_parse_and_progress():
    good = stream(
        {"type": "session", "version": 3, "id": "sess-9", "cwd": "/w"},
        {"type": "agent_start"},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "uname -m"}},
        {"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash", "isError": False,
         "result": {"content": [{"type": "text", "text": "arm64\n"}]}},
        {"type": "turn_end", "message": {"role": "assistant", "stopReason": "stop",
                                         "content": [{"type": "thinking", "thinking": "only the arch"},
                                                     {"type": "text", "text": "arm64"}],
                                         "usage": {"input": 71, "output": 24, "cacheRead": 1609, "totalTokens": 1704}}},
        {"type": "agent_end", "messages": []},
        {"type": "agent_settled", "aborted": False})
    res = PiBackend().parse(good, "", 0)
    assert res.ok and res.session == "sess-9" and res.final == "arm64"

    aborted = PiBackend().parse(good.replace('"aborted": false', '"aborted": true'), "", 0)
    assert not aborted.ok and "aborted" in aborted.error

    refused = PiBackend().parse(stream(
        {"type": "session", "id": "s1"},
        {"type": "turn_end", "message": {"role": "assistant", "stopReason": "error",
                                         "errorMessage": "provider refused", "content": []}}), "", 0)
    assert not refused.ok and "provider refused" in refused.error

    # a model call that ends by asking for a tool is mid-run, not a failed turn
    mid = PiBackend().parse(stream(
        {"type": "session", "id": "s2"},
        {"type": "turn_end", "message": {"role": "assistant", "stopReason": "toolUse", "content":
                                        [{"type": "text", "text": "posting now"}]}}), "", 0)
    assert mid.ok and mid.session == "s2"

    # a CLI that died before it streamed anything is an error, not an empty success
    dead = PiBackend().parse("", "boom", 1)
    assert not dead.ok and "boom" in dead.error

    from openswarm.progress import Steps
    steps = Steps("/w", PiBackend().tool_kinds)
    for event in map(json.loads, good.splitlines()):
        PiBackend().read_event(event, steps)
    out = steps.result()
    assert out["actions"] == 1 and out["steps"][0]["kind"] == "run" and out["steps"][0]["status"] == "done"
    assert out["done"] and not out["error"] and out["tokens"]["input"] >= 1680 and out["tokens"]["output"] == 24


def test_pi_watchdog_sees_only_real_activity():
    backend = PiBackend()
    assert backend.is_heartbeat({"type": "message_update", "usage": {"totalTokens": 0},
                                 "assistantMessageEvent": {"type": "thinking_start", "contentIndex": 0}})
    assert not backend.is_heartbeat({"type": "message_update",
                                     "assistantMessageEvent": {"type": "text_delta", "delta": "arm"}})
