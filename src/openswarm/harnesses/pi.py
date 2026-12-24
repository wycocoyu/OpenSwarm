"""Pi: ``pi -p --mode json``, resumed with ``--session <id>``.

What is special about pi, and handled here:

- It has no per-run MCP option: servers come from one file, ``$PI_CODING_AGENT_DIR``'s
  ``mcp.json``. Every worker uses the same ``openswarm`` entry, registered once with
  ``exposure: "direct"`` so the four board tools are plain tools; the worker's identity
  (``OPENSWARM_DIR``, ``OPENSWARM_MEMBER``) rides in the pi process environment, which pi
  passes to the servers it starts.
- The MCP bridge is a built-in extension: ``--no-extensions`` alone takes the board tools
  away with it, so a worker runs ``-ne -e builtin:mcp``. That keeps the user's own
  extensions (session naming, linters, formatters) out of a worker's turns.
- It takes the prompt as a positional message, never on stdin, and its session ids are
  caller-chosen: ``--session-id <id>`` opens that session, creating it if it is missing,
  which is how a worker keeps one conversation across turns without reading the id back.
- Nothing stops a tool from asking: headless pi runs the tools it was given and grants
  project-local files with ``--approve``. There is no sandbox to put commands in, so safe mode
  takes tools *away* with ``--exclude-tools``: an allowlist (``--tools``) would silently drop
  the board tools along with the built-ins.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from typing import Any
from pathlib import Path

from .base import (PROMPT_ARG, SERVER_NAME, Backend, Launch, TurnResult, capabilities, executable_file,
                   extra_tools, json_lines, readable, tail, worker_mode)

# How pi spells the same thing differently depending on where it came from.
# pi counts one "turn" per model call, so an assistant message that ends by asking for a
# tool is mid-run, not a failure. These are how pi spells "the model call ended normally".
_DONE_STOPS = ("stop", "end_turn", "tool_use", "toolUse", "max_tokens", "length")


def config_path() -> Path:
    """pi's agent directory: ``$PI_CODING_AGENT_DIR``, else ``~/.pi/agent``."""
    root = os.environ.get("PI_CODING_AGENT_DIR") or os.path.expanduser("~/.pi/agent")
    return Path(root) / "mcp.json"


class PiBackend(Backend):
    name = "pi"
    label = "Pi"
    binary = "pi"
    can_fork = True          # pi --fork <id> copies a session into the current directory
    model_hint = "provider/model as pi lists it (see `models`), e.g. magpie/qoder/efficient"
    efforts = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
    effort_hint = "off, minimal, low, medium, high, xhigh, max (pi's --thinking levels)"
    tool_kinds = {"read": "read", "grep": "search", "find": "search", "ls": "search", "bash": "run",
                  "powershell": "run", "edit": "edit", "write": "write", "todowrite": "plan"}

    _models: tuple[float, list[str]] | None = None

    def inside(self) -> bool:
        return bool(os.environ.get("PI_SESSION_ID")) and not os.environ.get("OPENSWARM_MEMBER")

    def coordinator_session(self) -> str | None:
        return os.environ.get("PI_SESSION_ID") or None

    def executable(self) -> str:
        pinned = os.environ.get("OPENSWARM_PI_BIN")
        return pinned if executable_file(pinned) else "pi"

    def available(self) -> bool:
        return shutil.which(self.executable()) is not None

    def missing(self) -> str:
        return "pi needs the Pi coding agent CLI (`pi`) on PATH"

    def models(self) -> list[str]:
        """The ``provider/model`` ids this pi has enabled, cached for ten minutes.

        ``pi --list-models`` prints a table whose first two columns are the provider and the
        model, and the pair joined by ``/`` is what ``--model`` takes.
        """
        now = time.time()
        if self._models and now - self._models[0] < 600:
            return self._models[1]
        try:
            out = subprocess.run([self.executable(), "--list-models"], capture_output=True, text=True,
                                 timeout=60, stdin=subprocess.DEVNULL)
            rows = out.stdout.splitlines() if out.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):
            rows = []
        found = [f"{parts[0]}/{parts[1]}" for line in rows if len(parts := line.split()) >= 2
                 and parts[0] != "provider" and "-" not in parts[0]]
        self._models = (now, found)
        return self._models[1]

    # ---- the one MCP entry ---------------------------------------------------

    @staticmethod
    def ensure_server(server: dict[str, Any]) -> None:
        """Register ``openswarm`` in pi's mcp.json unless a working entry is there.

        The entry carries no swarm settings: a coordinator gets the coordinator's tools
        from it, and a worker's pi passes its own environment down to it.

        ``OPENSWARM_PI_MCP=0`` keeps this from writing the file at all, so a person who took
        the entry out does not get it back on the next worker. It never removes an entry that
        is already there, gated or not: taking away a line someone put there is not what this
        function does.
        """
        if os.environ.get("OPENSWARM_PI_MCP", "").strip() == "0":
            return
        path = config_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if os.path.exists(path) else {}
        except (OSError, ValueError):
            return  # never overwrite a config we cannot read
        if not isinstance(data, dict):
            return
        servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            return
        entry = servers.get(SERVER_NAME)
        if isinstance(entry, dict) and executable_file(shutil.which(str(entry.get("command", ""))) or str(entry.get("command", ""))):
            return
        servers[SERVER_NAME] = dict(entry or {}, command=server["command"], args=list(server["args"]), exposure="direct")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    # ---- a turn ---------------------------------------------------------------

    def launch(self, member, server, swarm_dir):
        self.ensure_server(server)
        argv = [self.executable(), "-p", "--mode", "json", "--offline", "--approve",
                "--no-skills", "--no-context-files", "-ne", "-e", "builtin:mcp"]
        # An allowlist here silently drops pi's MCP tools, so limits go through --exclude-tools
        # and the board tools stay reachable under their pi names (mcp__openswarm__*).
        if worker_mode() != "full" and "run" not in capabilities():
            argv += ["--exclude-tools", "bash,powershell"]
        # pi names its own session: --session-id opens it and creates it when missing, so a
        # retried first turn lands back in the same conversation instead of starting a new one.
        if member.get("fork_session") and not member.get("session_ready"):
            argv += ["--fork", member["fork_session"]]  # warm start from another session's context
        argv += ["--session-id", member.get("session") or str(uuid.uuid4())]
        if member.get("model"):
            argv += ["--model", member["model"]]
        if member.get("effort"):
            argv += ["--thinking", member["effort"]]
        argv += ["--", PROMPT_ARG]
        return Launch(argv, dict(os.environ), prompt_on_stdin=False)

    def hint(self, error):
        if "exceed max length" in error or "context" in error.lower() and "length" in error.lower():
            return "pi keeps the whole conversation; start the worker fresh with swarm{action:\"kill\"} and add again."
        if "Unknown model" in error or "no model" in error.lower():
            return "Pass a model pi knows, spelled provider/model as `swarm{action:\"models\"}` lists it."
        if "mcp" in error.lower():
            return ("pi loads its MCP bridge as a built-in extension: the worker runs with "
                    "-ne -e builtin:mcp, and openswarm must be in pi's mcp.json with exposure \"direct\".")
        return ""

    def _text(self, message: dict[str, Any]) -> str:
        return "".join(part.get("text", "") for part in message.get("content") or []
                       if isinstance(part, dict) and part.get("type") == "text")

    def parse(self, stdout, stderr, returncode):
        session = None
        final = ""
        error = ""
        for event in json_lines(stdout):
            kind = event.get("type")
            if kind == "session":
                session = event.get("id") or session
            elif kind == "turn_end":
                message = event.get("message") or {}
                if message.get("role") != "assistant":
                    continue
                if self._text(message).strip():
                    final = self._text(message)
                stop = str(message.get("stopReason") or "")
                if stop and stop not in _DONE_STOPS and not error:
                    error = str(message.get("errorMessage") or f"turn ended: {stop}")
            elif kind == "agent_settled" and event.get("aborted"):
                error = error or "turn aborted"
        if returncode != 0 and not error:
            error = tail(stderr) or f"pi exited with code {returncode}"
        if error or (returncode != 0):
            return TurnResult(False, session, final, readable(error or tail(stderr) or f"pi exited with code {returncode}"))
        if not final.strip() and not session:
            return TurnResult(False, None, "", readable(tail(stderr) or "pi produced nothing"))
        return TurnResult(True, session, final)

    def read_event(self, event, steps):
        kind = event.get("type")
        if kind == "tool_execution_start":
            steps.tool(event.get("toolCallId"), str(event.get("toolName") or ""), event.get("args"))
        elif kind == "tool_execution_end":
            steps.close(event.get("toolCallId"), bool(event.get("isError")), event.get("result"))
        elif kind == "message_update":
            piece = event.get("assistantMessageEvent") or {}
            low = str(piece.get("type") or "")
            if low.startswith("text"):
                # a reply arrives in pieces: all pieces of one content index make one step
                steps.stream_text(f"pi-{piece.get('contentIndex')}", piece.get("delta") or piece.get("text"))
            elif low == "thinking_delta":
                steps.words("think", piece.get("delta"))
            usage = event.get("usage")
            if isinstance(usage, dict) and usage.get("totalTokens"):
                steps.tokens(usage.get("input"), usage.get("output"))
        elif kind == "turn_end":
            message = event.get("message") or {}
            if message.get("role") == "assistant":
                stop = str(message.get("stopReason") or "")
                usage = message.get("usage") or {}
                if isinstance(usage, dict) and usage.get("totalTokens"):
                    steps.tokens((usage.get("input") or 0) + (usage.get("cacheRead") or 0), usage.get("output"))
                steps.finish(f"turn ended: {stop}" if stop and stop not in _DONE_STOPS else None,
                             final=self._text(message) or None)
        elif kind == "agent_start" or kind in ("session", "turn_start", "message_start"):
            return True
        else:
            return kind == "agent_end"
        return True

    def is_heartbeat(self, event) -> bool:
        # A message_update that carries neither a text delta nor tokens is pi saying it is still waiting.
        if event.get("type") != "message_update":
            return False
        piece = (event.get("assistantMessageEvent") or {}).get("type")
        return piece not in ("text_delta", "thinking_delta") and not (event.get("usage") or {}).get("totalTokens")
