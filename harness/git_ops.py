"""Git worktree, protected-path matching, rebase/fast-forward merge, and revert."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import PurePosixPath, Path
import shutil
import subprocess
import time
from typing import Iterator


class GitError(RuntimeError):
    """Raised when a git command fails."""


def git(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def current_branch(repo: Path) -> str:
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def head_sha(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def is_clean(repo: Path, *, ignore_untracked: bool = False) -> bool:
    args = ["status", "--porcelain"]
    if ignore_untracked:
        args.append("--untracked-files=no")
    return git(repo, *args) == ""


def ensure_worktree(repo: Path, worktree_dir: Path, task_id: str, focus_branch: str) -> tuple[Path, str]:
    """Create or reuse an isolated worktree on branch `task/<id>` off focus_branch."""
    branch = f"task/{task_id}"
    wt = worktree_dir / task_id
    worktree_dir.mkdir(parents=True, exist_ok=True)
    if wt.exists():
        return wt, branch
    exists = subprocess.run(
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    ).returncode == 0
    if exists:
        git(repo, "worktree", "add", str(wt), branch)
    else:
        git(repo, "worktree", "add", str(wt), "-b", branch, focus_branch)
    return wt, branch


def remove_worktree(repo: Path, wt: Path) -> None:
    if not wt.exists():
        return
    proc = subprocess.run(
        ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 and wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
        git(repo, "worktree", "prune", check=False)


def changed_files(wt: Path, base_branch: str) -> list[str]:
    out = git(wt, "diff", "--name-only", f"{base_branch}...HEAD")
    return [line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()]


def diff_text(wt: Path, base_branch: str, max_chars: int = 40_000) -> str:
    out = git(wt, "diff", f"{base_branch}...HEAD")
    if len(out) > max_chars:
        return out[:max_chars] + f"\n... [diff truncated at {max_chars} chars]"
    return out


def match_protected(paths: list[str], patterns: tuple[str, ...]) -> list[str]:
    """Return paths matching any protected glob pattern."""
    hits: list[str] = []
    for p in paths:
        pp = PurePosixPath(p)
        for pat in patterns:
            norm = pat.replace("\\", "/")
            if norm.endswith("/**"):
                prefix = norm[:-3].rstrip("/")
                if p == prefix or p.startswith(prefix + "/"):
                    hits.append(p)
                    break
            elif pp.match(norm):
                hits.append(p)
                break
    return hits


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    commit: str = ""
    error: str = ""


@contextmanager
def merge_lock(lock_path: Path, timeout_s: float = 300.0, poll_s: float = 0.05) -> Iterator[None]:
    """Serialize rebase -> verify -> fast-forward across concurrent workers."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(fd)
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise GitError(f"Timed out waiting for merge lock {lock_path}")
            time.sleep(poll_s)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def rebase_onto(wt: Path, focus_branch: str) -> tuple[bool, bool, str]:
    """Rebase task worktree onto focus_branch. Returns (ok, moved, sha_or_error)."""
    if not is_clean(wt, ignore_untracked=True):
        return False, False, "Worktree has uncommitted tracked changes."
    before = head_sha(wt)
    try:
        git(wt, "rebase", focus_branch)
    except GitError as exc:
        git(wt, "rebase", "--abort", check=False)
        return False, False, f"Rebase conflict onto {focus_branch}: {exc}"
    after = head_sha(wt)
    return True, after != before, after


def fast_forward(repo: Path, wt: Path, branch: str, focus_branch: str) -> MergeOutcome:
    """Fast-forward focus_branch in repo to match wt's branch HEAD."""
    if not is_clean(wt, ignore_untracked=True):
        return MergeOutcome(ok=False, error="Worktree has uncommitted tracked changes.")
    if not is_clean(repo, ignore_untracked=True):
        return MergeOutcome(ok=False, error=f"Primary repo {repo} has uncommitted tracked changes; commit or stash first.")
    sha = head_sha(wt)
    if current_branch(repo) == focus_branch:
        try:
            git(repo, "merge", "--ff-only", branch)
        except GitError as exc:
            return MergeOutcome(ok=False, error=f"Fast-forward merge failed: {exc}")
    else:
        try:
            git(repo, "fetch", ".", f"{branch}:{focus_branch}")
        except GitError as exc:
            return MergeOutcome(ok=False, error=f"Fast-forward ref update failed: {exc}")
    return MergeOutcome(ok=True, commit=sha)


def rebase_and_fast_forward(repo: Path, wt: Path, branch: str, focus_branch: str) -> MergeOutcome:
    """Rebase task branch onto focus_branch inside wt, then fast-forward focus_branch."""
    if not is_clean(repo, ignore_untracked=True):
        return MergeOutcome(ok=False, error=f"Primary repo {repo} has uncommitted tracked changes; commit or stash first.")
    ok, _moved, info = rebase_onto(wt, focus_branch)
    if not ok:
        return MergeOutcome(ok=False, error=info)
    return fast_forward(repo, wt, branch, focus_branch)


def push_branch(wt: Path, remote: str, branch: str) -> None:
    """Push a task branch to the configured remote using force-with-lease."""
    git(wt, "push", "-u", remote, branch, "--force-with-lease")


def revert_commit(repo: Path, focus_branch: str, sha: str) -> str:
    """Revert a landed commit on focus_branch and return the new commit SHA."""
    if current_branch(repo) != focus_branch:
        raise GitError(f"Checkout {focus_branch} in {repo} before reverting.")
    if not is_clean(repo, ignore_untracked=True):
        raise GitError(f"Primary repo {repo} has uncommitted tracked changes; commit or stash before reverting.")
    git(repo, "revert", "--no-edit", sha)
    return head_sha(repo)
