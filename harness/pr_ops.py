"""Opt-in pull request lifecycle adapter (via `gh` CLI or compatible command)."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

from .config import HarnessConfig
from .runners import resolve_command


_PR_URL_RE = re.compile(r"https?://[^\s<>\"']+/pull/(\d+)\b")
_ANY_URL_RE = re.compile(r"https?://[^\s<>\"']+")


@dataclass(frozen=True)
class PrOutcome:
    ok: bool
    url: str = ""
    number: str = ""
    error: str = ""


def _base_argv(cfg: HarnessConfig) -> list[str]:
    raw = cfg.pr_command.strip() or "gh"
    if Path(raw).is_file():
        return [sys.executable, raw] if raw.lower().endswith(".py") else [raw]
    parts = shlex.split(raw, posix=(os.name != "nt"))
    parts = [p.strip('"').strip("'") for p in parts if p]
    if not parts:
        return [resolve_command("gh")]
    if Path(parts[0]).is_file() and parts[0].lower().endswith(".py"):
        return [sys.executable, *parts]
    parts[0] = resolve_command(parts[0])
    return parts


def _extract_pr_url(text: str) -> tuple[str, str]:
    m = _PR_URL_RE.search(text)
    if m:
        return m.group(0), m.group(1)
    urls = _ANY_URL_RE.findall(text)
    if urls:
        url = urls[-1]
        return url, _extract_pr_number(url)
    return "", ""


def _extract_pr_number(url: str) -> str:
    m = re.search(r"/pull/(\d+)\b", url)
    return m.group(1) if m else ""


def _run_pr(cfg: HarnessConfig, args: list[str], *, timeout_s: int = 120) -> tuple[bool, str, str]:
    argv = [*_base_argv(cfg), *args]
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cfg.root),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout_s,
        )
        return proc.returncode == 0, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return False, "", f"PR command timed out after {timeout_s}s: {' '.join(args[:2])}"
    except OSError as exc:
        return False, "", f"Failed to run PR command {cfg.pr_command!r}: {exc}"


def pr_available(cfg: HarnessConfig) -> bool:
    argv = _base_argv(cfg)
    return bool(shutil.which(argv[0]) or Path(argv[0]).is_file())


def pr_auth_status(cfg: HarnessConfig) -> tuple[bool, str]:
    ok, out, err = _run_pr(cfg, ["auth", "status"], timeout_s=30)
    detail = ((out + "\n" + err).strip().splitlines() or [""])[0].strip()
    if ok:
        return True, detail or "authenticated"
    return False, detail or f"not logged in — run `{cfg.pr_command} auth login`"


def create_pr(
    cfg: HarnessConfig,
    branch: str,
    title: str,
    body_file: Path,
    *,
    draft: bool,
) -> PrOutcome:
    args = [
        "pr",
        "create",
        "--base",
        cfg.focus_branch,
        "--head",
        branch,
        "--title",
        title,
        "--body-file",
        str(body_file),
    ]
    if draft:
        args.append("--draft")
    ok, out, err = _run_pr(cfg, args)
    if not ok:
        return PrOutcome(ok=False, error=(err or out or "gh pr create failed")[:500])
    url, num = _extract_pr_url(out or err)
    if not url:
        return PrOutcome(ok=False, error=f"PR command succeeded but returned no URL: {(out or err)[:300]}")
    return PrOutcome(ok=True, url=url, number=num)


def update_pr(cfg: HarnessConfig, pr_url: str, title: str, body_file: Path) -> PrOutcome:
    args = ["pr", "edit", pr_url, "--title", title, "--body-file", str(body_file)]
    ok, out, err = _run_pr(cfg, args)
    if not ok:
        return PrOutcome(ok=False, url=pr_url, error=(err or out or "gh pr edit failed")[:500])
    return PrOutcome(ok=True, url=pr_url, number=_extract_pr_number(pr_url))


def mark_pr_ready(cfg: HarnessConfig, pr_url: str) -> PrOutcome:
    ok, out, err = _run_pr(cfg, ["pr", "ready", pr_url])
    if not ok:
        return PrOutcome(ok=False, url=pr_url, error=(err or out or "gh pr ready failed")[:500])
    return PrOutcome(ok=True, url=pr_url, number=_extract_pr_number(pr_url))


def merge_pr(cfg: HarnessConfig, pr_url: str) -> PrOutcome:
    args = ["pr", "merge", pr_url, f"--{cfg.pr_merge_method}"]
    if cfg.pr_delete_branch:
        args.append("--delete-branch")
    ok, out, err = _run_pr(cfg, args)
    if not ok:
        return PrOutcome(ok=False, url=pr_url, error=(err or out or "gh pr merge failed")[:500])
    return PrOutcome(ok=True, url=pr_url, number=_extract_pr_number(pr_url))
