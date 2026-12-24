"""What every worker harness has in common.

A harness turns "run this prompt as the next turn of this worker" into a command
line (``launch``), turns the command's output back into a ``TurnResult`` (``parse``),
and turns its event stream into the steps the board shows (``read_event``). A worker
keeps one session across turns, so every wake resumes the same conversation.

Everything that only one harness needs lives in that harness's own module. This module
holds the interface and the helpers more than one harness uses.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..progress import Steps

SERVER_NAME = "openswarm"


@dataclass
class TurnResult:
    ok: bool
    session: str | None = None
    final: str = ""
    error: str = ""


@dataclass
class Launch:
    argv: list[str]
    env: dict[str, str]
    member_updates: dict[str, Any] = field(default_factory=dict)
    # The prompt goes to the CLI's stdin, unless the CLI only takes it as an argument:
    # then every PROMPT_ARG in ``argv`` is replaced with the prompt text.
    prompt_on_stdin: bool = True


PROMPT_ARG = "{openswarm:prompt}"


def worker_mode() -> str:
    """``safe`` (default) or ``full``: how much a worker may do without asking."""
    mode = os.environ.get("OPENSWARM_WORKER_MODE", "safe").strip().lower()
    return mode if mode in ("safe", "full") else "safe"


# What a safe-mode worker may do besides editing files in its own folder and using git.
# The user picks them once, in OPENSWARM_WORKER_ALLOW, and every worker gets them, so a
# running swarm never waits for anyone to grant a permission. Each harness turns them
# into its own settings.
CAPABILITIES = ("web", "run")  # web: search and read the web; run: any command, in a sandbox


def capabilities() -> frozenset[str]:
    """The capabilities in ``OPENSWARM_WORKER_ALLOW`` (comma-separated; default all of them)."""
    raw = os.environ.get("OPENSWARM_WORKER_ALLOW")
    if raw is None:
        return frozenset(CAPABILITIES)
    return frozenset(c for c in (x.strip().lower() for x in raw.split(",")) if c in CAPABILITIES)


def worker_access() -> str:
    """What workers may do, for status replies: ``safe (web, run)`` or ``full``."""
    if worker_mode() == "full":
        return "full"
    caps = [c for c in CAPABILITIES if c in capabilities()]
    return f"safe ({', '.join(caps) or 'edit and git only'})"


# The git commands a worker needs to inspect and commit its own work.
SAFE_GIT = ("status", "diff", "log", "show", "add", "commit", "branch", "rev-parse")

# What the ``tests`` preset (``OPENSWARM_CLAUDE_TOOLS``, ``OPENSWARM_AGY_TOOLS``) lets
# workers run: the usual ways to run a project's tests and builds. These run project
# code, so they are opt-in.
TEST_COMMANDS = (
    "pytest", "python -m pytest", "python3 -m pytest", "python -m unittest", "python3 -m unittest",
    "python -m doctest", "python3 -m doctest", "uv run", "tox", "npm test", "npm run", "pnpm test",
    "pnpm run", "yarn test", "yarn run", "npx vitest", "npx jest", "go test", "go build", "go vet",
    "cargo test", "cargo build", "cargo check", "make", "mvn test", "gradle test", "./gradlew test",
    "dotnet test", "swift test",
)


def extra_tools(env_var: str, rule: str) -> list[str]:
    """Permission rules from ``env_var`` (comma-separated), with the word ``tests``
    expanded to ``TEST_COMMANDS`` in the harness's own rule syntax (``rule`` has one
    ``{}`` for the command)."""
    out: list[str] = []
    for item in os.environ.get(env_var, "").split(","):
        item = item.strip()
        if item == "tests":
            out += [rule.format(cmd) for cmd in TEST_COMMANDS]
        elif item:
            out.append(item)
    return out


def git_common_dir(cwd: str) -> str | None:
    """The repository's shared git directory (``.git``, or the main checkout's ``.git``
    for a worktree), so a sandboxed worker can be allowed to commit."""
    try:
        out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd,
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    return os.path.realpath(out.stdout.strip())  # sandboxes want physical paths (/tmp is a link on macOS)


def git_dir_outside(cwd: str) -> str | None:
    """The repository's shared git directory when it lies outside ``cwd`` (a git worktree)."""
    git_dir = git_common_dir(cwd)
    if git_dir is None:
        return None
    root = os.path.realpath(cwd)
    return None if git_dir == root or git_dir.startswith(root + os.sep) else git_dir


def json_lines(text: str):
    """The JSON objects in ``text``, one per line; other lines are skipped."""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def tail(text: str, limit: int = 600) -> str:
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def readable(text: str, limit: int = 600) -> str:
    """An error message as a person would want to read it: provider errors often
    arrive as JSON escaped several times over, so drop the escaping and keep the start."""
    text = re.sub(r'\\+"', '"', text)
    text = re.sub(r"\\+n", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + "..."


# How providers say "this model has no room left right now", in their own words: 429 and
# its phrases, the rate-limit and insufficient-quota codes, the allowance phrasings, and
# the Chinese forms a plan-capped answer comes back as.
_QUOTA_RE = re.compile(
    r"(?<!\d)429(?!\d)"            # the status code, not a longer number that holds it
    r"|rate[\s_-]*limit|too many requests"
    r"|insufficient[\s_-]*quota|\bquota|allowance"
    r"|not asked again before"
    r"|用量上限|额度|配额|限额",
    re.I,
)


def is_quota_error(text: str) -> bool:
    """Did this turn die because the model is out of quota or rate limited?

    Such a failure deserves its own report: the one thing that works is switching that
    member to another model, and nothing clears on its own. Everything else (a missing
    command, a refused permission, a crash) stays an ordinary error.
    """
    return bool(_QUOTA_RE.search(text or ""))


_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_VERSION_CACHE: dict[str, tuple[float, tuple[int, ...] | None]] = {}
VERSION_CACHE_SECONDS = 600


def cli_version(path: str) -> tuple[int, ...] | None:
    """``(major, minor, patch)`` from ``<path> --version``, cached for a few minutes."""
    now = time.time()
    hit = _VERSION_CACHE.get(path)
    if hit and now - hit[0] < VERSION_CACHE_SECONDS:
        return hit[1]
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL)
        match = _VERSION_RE.search(out.stdout or "")
        version = tuple(int(x) for x in match.groups()) if match else None
    except (OSError, subprocess.SubprocessError):
        version = None
    _VERSION_CACHE[path] = (now, version)
    return version


def version_text(version: tuple[int, ...] | None) -> str:
    return ".".join(map(str, version)) if version else "unknown version"


def executable_file(path: str | None) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def existing(paths: list[str]) -> list[str]:
    """The executable files among ``paths``, without duplicates (by real path)."""
    unique, seen = [], set()
    for path in paths:
        if executable_file(path) and os.path.realpath(path) not in seen:
            seen.add(os.path.realpath(path))
            unique.append(path)
    return unique


def newest(paths: list[str], fallback: str) -> str:
    """The path whose ``--version`` is highest, else ``fallback``."""
    best, best_version = fallback, None
    for path in paths:
        version = cli_version(path)
        if version and (best_version is None or version > best_version):
            best, best_version = path, version
    return best


class Backend:
    """One worker harness. Subclasses override what differs; the defaults suit a CLI
    found on PATH by ``binary``."""

    name = ""              # the ``backend`` value in ``swarm{action:"add"}``
    label = ""             # how people know it, e.g. "Claude Code"
    binary = ""
    can_fork = True        # can a worker start from another session's conversation?
    model_hint = "the CLI's own model name"
    effort_hint = ""       # the reasoning effort values this CLI takes, for `models`; empty: none to set
    efforts: tuple[str, ...] = ()  # the same values as a list for the board to offer; empty: typed by hand
    tool_kinds: dict[str, str] = {}  # this CLI's tool names, as progress step kinds

    # ---- finding the CLI --------------------------------------------------

    def executable(self) -> str:
        return self.binary

    def available(self) -> bool:
        return shutil.which(self.executable()) is not None

    def missing(self) -> str:
        """Why ``available()`` is false, for the user."""
        return f"the {self.label or self.name} CLI ({self.binary}) is not on PATH"

    def inside(self) -> bool:
        """Is this process running inside this harness (as its MCP server)?"""
        return False

    def coordinator_session(self) -> str | None:
        """The session id of the coordinator running inside this harness, for forks."""
        return None

    def check_model(self, model: str) -> None:
        """Raise ``ValueError`` when ``model`` is not written the way this CLI takes it."""

    def check_effort(self, model: str, effort: str) -> None:
        """Raise ``ValueError`` when this CLI cannot run ``model`` at reasoning ``effort``."""

    def models(self) -> list[str]:
        """The models this CLI has here, when it can say; empty when unknown."""
        return []

    # ---- running a turn --------------------------------------------------

    def launch(self, member: dict[str, Any], server: dict[str, Any], swarm_dir: Path) -> Launch:
        raise NotImplementedError

    def parse(self, stdout: str, stderr: str, returncode: int) -> TurnResult:
        raise NotImplementedError

    def describe(self, program: str, member: dict[str, Any]) -> str:
        """Which program and model a turn ran on, for error reports."""
        name = self.label or program
        version = f" {version_text(cli_version(program))} at {program}" if self.label else ""
        effort = f", effort {member['effort']}" if member.get("effort") else ""
        return f"{name}{version}, model {member.get('model') or 'CLI default'}{effort}"

    def hint(self, error: str) -> str:
        """Advice to add to an error report, when the error is a known kind."""
        return ""

    def is_heartbeat(self, event: dict[str, Any]) -> bool:
        """Is this event only a sign of life (the CLI is waiting on a tool), not progress?
        A turn whose stream holds nothing but heartbeats counts as quiet."""
        return False

    # ---- progress ----------------------------------------------------------

    def read_event(self, event: dict[str, Any], steps: "Steps") -> bool:
        """Record one event of this CLI's stream in ``steps``; False if it is not one."""
        return False
