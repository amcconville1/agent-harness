"""Git worktree, protected-path matching, rebase/fast-forward merge, and revert."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import re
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
    out = git(wt, "diff", "--no-renames", "--name-only", f"{base_branch}...HEAD")
    return [line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()]


def diff_text(wt: Path, base_branch: str, max_chars: int = 40_000) -> str:
    out = git(wt, "diff", f"{base_branch}...HEAD")
    if len(out) > max_chars:
        return out[:max_chars] + f"\n... [diff truncated at {max_chars} chars]"
    return out


def diff_line_count(wt: Path, base_branch: str) -> int | None:
    """Return total added+deleted lines vs base_branch, or None if any changed file is binary."""
    out = git(wt, "diff", "--numstat", f"{base_branch}...HEAD")
    total = 0
    for line in out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 2:
            continue
        if parts[0] == "-" or parts[1] == "-":
            return None
        total += int(parts[0]) + int(parts[1])
    return total


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a repo-relative glob supporting `*`, `?`, and `**` anywhere."""
    norm = pattern.replace("\\", "/").lstrip("./")
    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm[i : i + 3] == "**/":
            parts.append("(?:.+/)?")
            i += 3
        elif norm[i : i + 3] == "/**" and i + 3 == n:
            parts.append("(?:/.*)?")
            i += 3
        elif norm[i : i + 2] == "**":
            parts.append(".*")
            i += 2
        elif norm[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def match_protected(paths: list[str], patterns: tuple[str, ...]) -> list[str]:
    """Return paths matching any protected glob pattern."""
    compiled = [_glob_to_regex(pat) for pat in patterns if pat]
    hits: list[str] = []
    for p in paths:
        norm_p = p.replace("\\", "/").lstrip("./")
        if any(rx.match(norm_p) for rx in compiled):
            hits.append(p)
    return hits


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    commit: str = ""
    error: str = ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_lock_pid(lock_path: Path) -> int | None:
    try:
        raw = lock_path.read_text(encoding="ascii", errors="ignore").strip()
        return int(raw.splitlines()[0]) if raw else None
    except (OSError, ValueError):
        return None


def is_lock_stale(lock_path: Path, *, stale_after_s: float = 2.0) -> bool:
    """Return True if lock_path does not exist or belongs to a dead process."""
    if not lock_path.exists():
        return True
    pid = _read_lock_pid(lock_path)
    if pid is not None:
        return not _pid_alive(pid)
    try:
        age = time.time() - lock_path.stat().st_mtime
    except OSError:
        return True
    return age >= stale_after_s


@contextmanager
def file_lock(
    lock_path: Path,
    timeout_s: float = 300.0,
    poll_s: float = 0.05,
    stale_after_s: float = 2.0,
) -> Iterator[None]:
    """Acquire an exclusive PID lock file with stale-PID crash recovery."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(fd)
        except FileExistsError:
            if is_lock_stale(lock_path, stale_after_s=stale_after_s):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                holder = _read_lock_pid(lock_path)
                who = f" (held by pid {holder})" if holder else ""
                raise GitError(f"Timed out waiting for lock {lock_path}{who}")
            time.sleep(poll_s)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def task_lock_path(state_dir: Path, task_id: str) -> Path:
    return state_dir / "locks" / f"{task_id}.lock"


@contextmanager
def task_lock(state_dir: Path, task_id: str) -> Iterator[None]:
    """Prevent concurrent runs on the same task across CLI and board processes."""
    with file_lock(task_lock_path(state_dir, task_id), timeout_s=0.0):
        yield


@contextmanager
def merge_lock(lock_path: Path, timeout_s: float = 300.0, poll_s: float = 0.05) -> Iterator[None]:
    """Serialize rebase -> verify -> fast-forward across concurrent workers."""
    with file_lock(lock_path, timeout_s=timeout_s, poll_s=poll_s):
        yield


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


def has_remote(repo: Path, remote: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", remote],
            capture_output=True,
        ).returncode
        == 0
    )


def sync_focus_branch(repo: Path, remote: str, focus_branch: str) -> str:
    """Fetch remote focus_branch and fast-forward local focus_branch; return new SHA or ''."""
    if not has_remote(repo, remote):
        return ""
    try:
        git(repo, "fetch", remote, focus_branch)
        if current_branch(repo) == focus_branch:
            if is_clean(repo, ignore_untracked=True):
                git(repo, "merge", "--ff-only", "FETCH_HEAD")
                return head_sha(repo)
            return ""  # dirty checkout: local focus_branch did not move
        git(repo, "fetch", remote, f"{focus_branch}:{focus_branch}")
        return git(repo, "rev-parse", focus_branch)
    except GitError:
        return ""


def repo_snapshot(repo: Path) -> tuple[str, str]:
    """Capture (HEAD sha, porcelain status) to verify read-only or scoped agent calls."""
    return head_sha(repo), git(repo, "status", "--porcelain")


def revert_commit(repo: Path, focus_branch: str, sha: str) -> str:
    """Revert a landed commit on focus_branch and return the new commit SHA."""
    if current_branch(repo) != focus_branch:
        raise GitError(f"Checkout {focus_branch} in {repo} before reverting.")
    if not is_clean(repo, ignore_untracked=True):
        raise GitError(f"Primary repo {repo} has uncommitted tracked changes; commit or stash before reverting.")
    git(repo, "revert", "--no-edit", sha)
    return head_sha(repo)
