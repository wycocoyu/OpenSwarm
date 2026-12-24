"""Separate working copies for workers that edit at the same time as others."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

MODES = {"inherit": "inherit", "worktree": "worktree", "share": "worktree", "clone": "clone", "branch": "clone"}


def _git(*args: str, cwd: str | Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def _discard(top: str, target: Path) -> None:
    """Delete a workspace we could not finish, leaving the source checkout as it was."""
    if (target / ".git").is_file():
        subprocess.run(["git", "worktree", "remove", "--force", str(target)], cwd=top, capture_output=True)
    shutil.rmtree(target, ignore_errors=True)


def _carry_uncommitted(top: str, target: Path) -> None:
    """Reproduce the source checkout's uncommitted state in the workspace at ``target``.

    Tracked edits travel as one ``git diff HEAD --binary`` applied with ``--index``, which
    covers adds, renames, deletions and modifications at once; an edit that was unstaged in
    the source arrives staged, since one patch cannot keep the two apart. Untracked files are
    copied one by one from ``git ls-files --others --exclude-standard``, so what
    ``.gitignore`` hides stays hidden. A nested git repository is listed as a plain directory
    and stays behind too: the worker clones what it needs. A workspace that cannot be finished
    is deleted instead of being left half built, and the source checkout is only ever read.
    """
    try:
        diff = subprocess.run(["git", "diff", "HEAD", "--binary"], cwd=top, capture_output=True)
        if diff.returncode != 0:
            raise ValueError(f"git diff HEAD failed: {diff.stderr.decode(errors='replace').strip()}")
        if diff.stdout.strip():
            applied = subprocess.run(["git", "apply", "--index", "-"], cwd=target, input=diff.stdout,
                                     capture_output=True)
            if applied.returncode != 0:
                detail = (applied.stderr or applied.stdout).decode(errors="replace").strip()
                raise ValueError(f"git apply --index failed: {detail}")
        for rel in _git("ls-files", "--others", "--exclude-standard", "-z", cwd=top).split("\0"):
            source = Path(top) / rel
            if not (source.is_file() or source.is_symlink()):
                continue
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target / rel, follow_symlinks=False)
    except (OSError, ValueError) as exc:
        _discard(top, target)
        raise ValueError(f"workspace {target} was removed: the uncommitted work in {top} could not be "
                         f"carried over ({exc})") from exc


def create(mode: str, repo_dir: str, swarm_dir: Path, swarm_id: str, name: str) -> tuple[str, str]:
    """Make a working copy of the repository at ``repo_dir`` for worker ``name``.

    ``worktree`` adds a git worktree (same repository, new branch); ``clone``
    makes an independent local clone on a new branch. Both start where the author
    left off: at the repository's current commit plus its uncommitted work, so
    staged, unstaged and untracked files are there from the first turn. Ignored
    files stay behind. ``inherit`` runs in the checkout itself and copies nothing.
    Returns ``(path, branch)``.
    """
    top = _git("rev-parse", "--show-toplevel", cwd=repo_dir)
    rel = Path(repo_dir).resolve().relative_to(Path(top).resolve())
    branch = f"openswarm/{swarm_id[-4:]}-{name}"
    target = swarm_dir / "workspaces" / name
    if target.exists():
        raise ValueError(f"workspace {target} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode == "worktree":
        _git("worktree", "add", "-b", branch, str(target), "HEAD", cwd=top)
    else:
        _git("clone", "--quiet", "--local", top, str(target), cwd=top)
        _git("checkout", "--quiet", "-b", branch, cwd=target)
    _carry_uncommitted(top, target)
    return str(target / rel), branch
