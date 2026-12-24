"""A worktree or clone workspace starts with the author's uncommitted work in it."""

import os
import subprocess
from pathlib import Path

import pytest

from openswarm import prompts, workspace


def git(*args: str, cwd: Path) -> str:
    result = subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                            cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, f"git {' '.join(args)}: {result.stderr.strip()}"
    return result.stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    """A real repository whose checkout has staged, unstaged, untracked and ignored changes."""
    root = tmp_path / "repo"
    root.mkdir()
    git("init", "-q", cwd=root)
    for name in ("keep.txt", "staged.txt", "unstaged.txt", "removed.txt", "moved.txt"):
        (root / name).write_text("base\n")
    (root / ".gitignore").write_text("ignored.txt\nbuild/\n")
    git("add", ".", cwd=root)
    git("commit", "-qm", "init", cwd=root)
    (root / "staged.txt").write_text("staged\n")
    git("add", "staged.txt", cwd=root)
    (root / "unstaged.txt").write_text("unstaged\n")
    git("mv", "moved.txt", "renamed.txt", cwd=root)
    git("rm", "-q", "removed.txt", cwd=root)
    (root / "untracked.txt").write_text("untracked\n")
    (root / "ignored.txt").write_text("ignored\n")
    (root / "build").mkdir()
    (root / "build" / "cache.txt").write_text("ignored\n")
    (root / "notes").mkdir()
    (root / "notes" / "draft.txt").write_text("draft\n")
    vendored = root / "vendored"
    vendored.mkdir()
    git("init", "-q", cwd=vendored)
    (vendored / "lib.txt").write_text("lib\n")
    git("add", "lib.txt", cwd=vendored)
    git("commit", "-qm", "inner", cwd=vendored)
    return root


def test_worktree_carries_staged_unstaged_and_untracked(tmp_path, repo):
    path, branch = workspace.create("worktree", str(repo), tmp_path / "swarm", "swarm1234", "w")
    work = Path(path)
    assert branch == "openswarm/1234-w" and (work / ".git").is_file()
    assert (work / "keep.txt").read_text() == "base\n"
    assert (work / "staged.txt").read_text() == "staged\n"
    assert (work / "unstaged.txt").read_text() == "unstaged\n"
    assert (work / "untracked.txt").read_text() == "untracked\n"
    assert (work / "notes" / "draft.txt").read_text() == "draft\n"
    assert (work / "renamed.txt").read_text() == "base\n" and not (work / "moved.txt").exists()
    assert not (work / "removed.txt").exists()


def test_clone_carries_the_same_work(tmp_path, repo):
    path, _ = workspace.create("clone", str(repo), tmp_path / "swarm", "swarm1234", "w")
    work = Path(path)
    assert (work / ".git").is_dir(), "a clone is its own repository"
    assert (work / "staged.txt").read_text() == "staged\n"
    assert (work / "untracked.txt").read_text() == "untracked\n"
    assert (work / "renamed.txt").exists() and not (work / "removed.txt").exists()


def test_ignored_files_never_travel(tmp_path, repo):
    for mode in ("worktree", "clone"):
        path, _ = workspace.create(mode, str(repo), tmp_path / mode, "swarm1234", "w")
        work = Path(path)
        assert not (work / "ignored.txt").exists(), f"{mode} carried an ignored file"
        assert not (work / "build").exists(), f"{mode} carried an ignored directory"
    assert (repo / "ignored.txt").exists() and (repo / "build" / "cache.txt").exists()


def test_the_source_checkout_keeps_its_own_state(tmp_path, repo):
    before = git("status", "--porcelain", cwd=repo)
    workspace.create("worktree", str(repo), tmp_path / "swarm", "swarm1234", "w")
    assert git("status", "--porcelain", cwd=repo) == before, "the author's checkout was not left alone"
    assert "staged.txt" in git("diff", "--cached", "--name-only", cwd=repo)


def test_a_nested_repository_stays_behind(tmp_path, repo):
    """``git ls-files --others`` reports an embedded repo as a directory, which is not ours to copy."""
    for mode in ("worktree", "clone"):
        path, _ = workspace.create(mode, str(repo), tmp_path / mode, "swarm1234", "w")
        work = Path(path)
        assert not (work / "vendored").exists(), f"{mode} tried to carry an inner repository"
        assert (work / "untracked.txt").read_text() == "untracked\n", f"{mode} lost the real work"
    assert (repo / "vendored" / ".git").is_dir(), "the author lost its inner repository"


def test_the_worker_is_told_its_uncommitted_work_came_along():
    assert "uncommitted" in prompts.WORKSPACE_NOTE
    assert "are not in" not in prompts.WORKSPACE_NOTE, "the note still promises a bare HEAD"


def test_a_clean_checkout_still_gets_a_plain_workspace(tmp_path):
    root = tmp_path / "clean"
    root.mkdir()
    git("init", "-q", cwd=root)
    (root / "a.txt").write_text("a\n")
    git("add", "a.txt", cwd=root)
    git("commit", "-qm", "init", cwd=root)
    for mode in ("worktree", "clone"):
        path, branch = workspace.create(mode, str(root), tmp_path / mode, "swarm5678", "w")
        work = Path(path)
        assert branch == "openswarm/5678-w" and (work / "a.txt").read_text() == "a\n"
        assert git("status", "--porcelain", cwd=work) == "", f"{mode} invented changes in a clean checkout"


def test_a_carry_that_fails_leaves_no_half_copied_workspace(tmp_path, repo):
    if os.geteuid() == 0:
        pytest.skip("root can read any file, so the copy below cannot fail")
    (repo / "locked.txt").write_text("locked\n")
    (repo / "locked.txt").chmod(0o000)
    try:
        with pytest.raises(ValueError, match="could not be carried over"):
            workspace.create("worktree", str(repo), tmp_path / "swarm", "swarm1234", "w")
        assert not (tmp_path / "swarm" / "workspaces" / "w").exists()
        assert len(git("worktree", "list", cwd=repo).splitlines()) == 1, "a workspace registration stayed behind"
        assert git("status", "--porcelain", cwd=repo), "the author's changes were taken away"
    finally:
        (repo / "locked.txt").chmod(0o600)
