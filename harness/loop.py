"""Core orchestration loop: worktree -> build -> checks -> cross-model review -> merge."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import time

from .config import CheckSpec, HarnessConfig, TierTarget
from .eval_gate import find_inline_eval, maybe_advance_baseline, rerun_inline_eval_after_rebase, run_inline_eval
from .git_ops import (
    GitError,
    changed_files,
    current_branch,
    diff_line_count,
    diff_text,
    ensure_worktree,
    fast_forward,
    git,
    has_remote,
    head_sha,
    is_clean,
    is_lock_stale,
    match_protected,
    merge_lock,
    push_branch,
    rebase_onto,
    remove_worktree,
    repo_snapshot,
    sync_focus_branch,
    task_lock,
    task_lock_path,
)
from .pr_ops import create_pr, mark_pr_ready, merge_pr, update_pr
from .reflect import record_merged_task_ledger
from .routing import is_quota_error, run_tier
from .runners import run_agent, run_process_tree
from .tasks import (
    Task,
    TaskState,
    is_paused,
    latest_task_verification,
    list_tasks,
    load_state,
    log_event,
    parse_task_file,
    render_pr_summary,
    save_pr_summary,
    save_run_log,
    save_state,
    ticket_review_current,
)
from .ticket_review import (
    extract_review_reasons as _extract_review_reasons,
    has_verdict as _has_verdict,
    record_cost as _record_cost,
    review_and_revise_ticket,
    review_passed as _review_passed,
    review_ticket,
)

__all__ = [
    "CheckResult",
    "approve_task",
    "deps_met",
    "land_task",
    "request_changes",
    "review_and_revise_ticket",
    "review_ticket",
    "run_project_checks",
    "run_task",
    "tick_once",
]


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    output: str
    duration_s: float
    full_output: str = ""


def _trim_output(text: str, limit: int = 4000) -> str:
    """Keep both the first error (head) and final summary (tail) when output exceeds limit."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.45)
    tail = limit - head - 40
    omitted = len(text) - head - tail
    return f"{text[:head]}\n... [{omitted} chars omitted] ...\n{text[-tail:]}"


def _format_check_failures(results: list[CheckResult], limit: int = 6000) -> tuple[str, str]:
    """Return (comma-separated failed names, structured multi-check feedback)."""
    failed = [r for r in results if not r.ok]
    if not failed:
        return "", ""
    names = ", ".join(r.name for r in failed)
    per = max(800, limit // len(failed))
    sections = [f"### Check `{r.name}` failed ({r.duration_s}s)\n{_trim_output(r.output, per)}" for r in failed]
    return names, "\n\n".join(sections)


def run_project_checks(
    cfg: HarnessConfig,
    cwd: Path,
    extra_checks: list[str] | None = None,
    *,
    artifacts_dir: Path | None = None,
) -> tuple[bool, list[CheckResult]]:
    """Run enabled checks from harness.toml plus task-specific checks, killing timed-out process trees."""
    results: list[CheckResult] = []
    specs: list[CheckSpec] = [c for c in cfg.checks if not c.gpu or cfg.gpu_checks_enabled]
    for i, cmd in enumerate(extra_checks or [], 1):
        specs.append(CheckSpec(name=f"task-check-{i}", command=cmd))
    env = os.environ.copy()
    env.update(cfg.loop_env)
    if artifacts_dir is not None:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        env["HARNESS_ARTIFACTS_DIR"] = str(artifacts_dir)
    any_failed = False
    for spec in specs:
        if any_failed and not spec.continue_on_fail:
            break
        t0 = time.monotonic()
        run_cwd = (cwd / spec.cwd).resolve()
        rc, raw_out, raw_err, timed_out = run_process_tree(
            spec.command,
            cwd=run_cwd,
            env=env,
            shell=True,
            timeout_s=spec.timeout_s,
        )
        dur = round(time.monotonic() - t0, 2)
        if timed_out:
            msg = f"Timed out after {spec.timeout_s}s"
            res = CheckResult(spec.name, False, msg, dur, msg)
        else:
            raw = (raw_out + "\n" + raw_err).strip()
            res = CheckResult(spec.name, rc == 0, _trim_output(raw), dur, raw)
        results.append(res)
        if not res.ok:
            any_failed = True
            if not spec.continue_on_fail:
                return False, results
    return (not any_failed), results


def _pick_tier(cfg: HarnessConfig, name: str) -> TierTarget:
    if name in cfg.tiers:
        return cfg.tiers[name]
    raise ValueError(f"Missing [tiers.{name}] in harness.toml")


def _format_gate_lines(cfg: HarnessConfig, task: Task) -> list[str]:
    """Render enabled check commands and optional inline eval gate for builder prompts."""
    repo_checks = [c for c in cfg.checks if not c.gpu or cfg.gpu_checks_enabled]
    names = [c.name for c in repo_checks] + [f"task-check-{i}" for i in range(1, len(task.checks) + 1)]
    lines = [f"- Automated checks that must pass: {', '.join(names) or '(none)'}."]
    for c in repo_checks:
        cwd_note = f" (cwd={c.cwd})" if c.cwd and c.cwd != "." else ""
        lines.append(f"  - {c.name}{cwd_note}: {c.command}")
    for i, cmd in enumerate(task.checks, 1):
        lines.append(f"  - task-check-{i}: {cmd}")
    ev = find_inline_eval(cfg)
    if ev is not None and (not ev.gpu or cfg.gpu_checks_enabled):
        cwd_note = f" (cwd={ev.cwd})" if ev.cwd and ev.cwd != "." else ""
        metrics = ", ".join(f"{k} {m.direction}±{m.tolerance:g}" for k, m in ev.metrics.items())
        metric_note = f"; metrics: {metrics}" if metrics else ""
        lines.append(
            f"- Inline eval gate `{ev.name}`{cwd_note}: `{ev.command}` "
            f"(writes JSON to `$HARNESS_EVAL_OUT`{metric_note})."
        )
    return lines


def _build_prompt(
    cfg: HarnessConfig,
    task: Task,
    feedback: str = "",
    *,
    human_feedback: list[str] | None = None,
    attempt: int = 1,
    build_failures: int = 0,
    review_rounds: int = 0,
    elapsed_s: float = 0.0,
) -> str:
    docs = ", ".join(cfg.docs) if cfg.docs else "AGENTS.md"
    warn = " — FINAL attempt before human escalation" if build_failures + 1 >= cfg.build_max_attempts else ""
    meter = (
        f"Runtime meter: build attempt {attempt} (failure budget {build_failures + 1}/{cfg.build_max_attempts})"
        f" | review rounds {review_rounds}/{cfg.review_max_rounds}"
        f" | step timeout {cfg.agent_timeout_s}s | prior elapsed {max(0.0, elapsed_s):.0f}s{warn}"
    )
    parts = [
        f"You are working on task {task.id}: {task.title}",
        f"Project: {cfg.project_name} (read {docs} first).",
        meter,
        "",
        "## Task Specification",
        task.body,
        "",
        "## Guardrails",
        "- Keep changes minimal, simple, and test-first (add/update tests for behavior changes).",
        *_format_gate_lines(cfg, task),
        f"- Protected paths (avoid unless required): {', '.join(cfg.protected) or '(none)'}.",
        "- Commit your green changes on this task branch before exiting (no AI co-author lines).",
    ]
    if human_feedback:
        notes = "\n".join(f"{i}. {item}" for i, item in enumerate(human_feedback, 1))
        parts.extend(
            [
                "",
                "## Human Feedback (Changes Requested — Must Address)",
                "Update the existing commits/files on this branch to satisfy every item below:",
                notes,
            ]
        )
    if feedback:
        parts.extend(["", "## Fix Required From Previous Step", feedback])
    return "\n".join(parts) + "\n"


def _review_prompt(
    task: Task,
    diff: str,
    round_num: int,
    *,
    prior_findings: list[str] | None = None,
    checks_summary: str = "",
    max_rounds: int | None = None,
    timeout_s: int | None = None,
    elapsed_s: float = 0.0,
    incremental_from: str = "",
) -> str:
    meter_line = ""
    if max_rounds is not None:
        t_part = f" | step timeout {timeout_s}s" if timeout_s is not None else ""
        warn = " — FINAL round before human escalation" if round_num >= max_rounds else ""
        meter_line = f"Runtime meter: review round {round_num}/{max_rounds}{t_part} | prior elapsed {max(0.0, elapsed_s):.0f}s{warn}\n"
    scope = (
        "This is a re-review. Verify ONLY whether the prior blockers below are resolved "
        "and that the fix introduced no new bugs. Do NOT open unrelated nitpicks.\n"
        f"Report at most {len(prior_findings)} blocker(s) — only unresolved prior blockers or direct regressions from the fix.\n"
        "Prior blockers:\n" + "\n".join(f"- {f}" for f in prior_findings) + "\n\n"
        if round_num > 1 and prior_findings
        else "Review ONLY this task's diff against the task specification. Ignore unrelated code.\n"
    )
    checks_line = f"Automated checks passed: {checks_summary}\n\n" if checks_summary else ""
    inc_line = f"Incremental diff since prior review ({incremental_from[:8]}); inspect worktree files directly if broader context is needed.\n\n" if incremental_from else ""
    trunc_line = (
        "NOTE: The diff below was truncated due to size; inspect the changed files directly in the worktree if needed.\n\n"
        if "... [diff truncated at " in diff
        else ""
    )
    return (
        f"Review round {round_num} for task {task.id}: {task.title}\n"
        f"{meter_line}"
        "You are read-only. Do NOT edit files or commit.\n"
        f"{scope}"
        f"{checks_line}"
        f"{inc_line}"
        f"{trunc_line}"
        "Only block on real defects (bugs, unmet criteria, missing tests, safety/lifetime issues, bloat). "
        "Output either `VERDICT: PASS` on its own line, or `VERDICT: FIX` followed by concrete "
        "`[category] file:line description` blockers where category is one of "
        "`bug`, `missing-test`, `criteria`, `bloat`, `style`, `safety`, `other`.\n\n"
        f"## Task Specification\n{task.body}\n\n"
        f"## Diff\n```diff\n{diff}\n```\n"
    )


def _write_pr_summary(
    cfg: HarnessConfig,
    task: Task,
    st: TaskState,
    files: list[str],
    check_results: list[CheckResult | dict],
    review_history: list[dict],
    protected_hits: list[str] | None = None,
) -> Path:
    checks = [
        c if isinstance(c, dict) else {"name": c.name, "ok": c.ok, "duration_s": c.duration_s} for c in check_results
    ]
    text = render_pr_summary(
        task,
        st,
        focus_branch=cfg.focus_branch,
        changed_files=files,
        checks=checks,
        review_history=review_history,
        protected_hits=protected_hits,
    )
    return save_pr_summary(cfg.state_path, task.id, text)


def _evaluate_human_gate(
    cfg: HarnessConfig,
    task: Task,
    files: list[str],
    *,
    approved_protected: bool = False,
    pr_url: str = "",
    eval_verdict: str = "",
    eval_suite: str = "",
    eval_summary: str = "",
) -> tuple[str, list[str], list[str], str]:
    """Classify post-review human gate: protected > visual/manual > eval > auto-merge."""
    protected_hits = match_protected(files, cfg.protected)
    visual_hits = match_protected(files, cfg.visual_gate_paths)
    pr_hint = f"Review PR {pr_url} and approve" if pr_url else "Approve"
    details: list[str] = []
    reason = ""
    if protected_hits and not approved_protected:
        reason = "protected"
        details.append(f"Touches protected paths ({', '.join(protected_hits)}).")
    elif (visual_hits or task.human_gate) and not approved_protected:
        reason = task.human_gate if task.human_gate in ("visual", "manual") else "visual"
        if visual_hits:
            details.append(f"Touches visual/feel paths ({', '.join(visual_hits)}).")
        else:
            details.append(f"Marked for {reason} review (`human_gate = {reason}`).")
    if cfg.eval_soft_gate_on_regression and eval_verdict in ("regressed", "invalid-eval", "not-comparable"):
        reason = reason or "eval"
        ev_info = f" ({eval_summary})" if eval_summary else ""
        details.append(f"Eval `{eval_suite or 'inline'}` {eval_verdict}{ev_info}.")
    if details:
        note = f"{' '.join(details)} {pr_hint} on Mission Control or `harness task approve {task.id}`."
        return reason, protected_hits, visual_hits, note
    return "", protected_hits, visual_hits, ""


def _save_checks_log(
    cfg: HarnessConfig, tid: str, attempt: int, results: list[CheckResult], *, suffix: str = ""
) -> Path:
    """Persist full untruncated check outputs under `<state_dir>/runs/<tid>/checks-<attempt>[<suffix>].log`."""
    tag = f"-{suffix.lstrip('-')}" if suffix else ""
    p = cfg.state_path / "runs" / tid / f"checks-{attempt:02d}{tag}.log"
    p.parent.mkdir(parents=True, exist_ok=True)
    parts = [
        f"=== {c.name}: {'PASS' if c.ok else 'FAIL'} ({c.duration_s}s) ===\n{c.full_output or c.output}\n"
        for c in results
    ]
    p.write_text("\n".join(parts), encoding="utf-8", newline="\n")
    return p


def _log_ref(log_path: Path) -> str:
    return f"Full untruncated log: {log_path.resolve()} (inspect this file if the excerpt above clipped the root cause)."


def _pause_for_human(
    cfg: HarnessConfig,
    st: TaskState,
    note: str,
    *,
    reason: str = "escalation",
) -> TaskState:
    st.status = "needs-human"
    st.gate_reason = reason
    st.note = note
    save_state(cfg.state_path, st)
    log_event(cfg.state_path, "task.needs_human", task=st.id, reason=reason, note=note)
    return st


def _sync_draft_pr(
    cfg: HarnessConfig,
    task: Task,
    st: TaskState,
    wt: Path,
    branch: str,
    files: list[str],
    check_results: list[CheckResult],
    review_history: list[dict],
    attempt: int,
) -> str | None:
    """Push branch and create or update the Draft PR. Returns error message or None."""
    pr_title = f"{task.id}: {task.title}"
    summary_path = _write_pr_summary(cfg, task, st, files, check_results, review_history)
    try:
        push_branch(wt, cfg.pr_remote, branch)
    except GitError as exc:
        return f"Push failed: {str(exc)[:300]}"
    if not st.pr_url:
        pr = create_pr(cfg, branch, pr_title, summary_path, draft=cfg.pr_draft)
        if not pr.ok:
            return f"PR creation failed: {pr.error[:300]}"
        st.pr_url = pr.url
        st.pr_number = pr.number
        save_state(cfg.state_path, st)
        log_event(cfg.state_path, "pr.created", task=task.id, url=pr.url, number=pr.number, draft=cfg.pr_draft)
    else:
        upd = update_pr(cfg, st.pr_url, pr_title, summary_path)
        if not upd.ok:
            return f"PR update failed: {upd.error[:300]}"
        log_event(cfg.state_path, "pr.updated", task=task.id, url=st.pr_url, number=st.pr_number, attempt=attempt)
    return None


def _should_skip_review(cfg: HarnessConfig, task: Task, wt: Path, files: list[str]) -> tuple[bool, str]:
    """Return (skip, reason) for opt-in selective review while preserving safety gates."""
    if task.review == "require" or task.human_gate or match_protected(files, cfg.protected) or match_protected(files, cfg.visual_gate_paths):
        return False, ""
    if task.review == "skip":
        return True, "task frontmatter review=skip"
    if cfg.review_only_paths and not match_protected(files, cfg.review_only_paths):
        return True, "outside review.only_paths"
    if cfg.review_skip_below_lines > 0:
        n = diff_line_count(wt, cfg.focus_branch)
        if n is not None and n <= cfg.review_skip_below_lines:
            return True, f"diff {n} lines <= skip_below_lines ({cfg.review_skip_below_lines})"
    return False, ""


def _run_code_review(
    cfg: HarnessConfig,
    task: Task,
    st: TaskState,
    wt: Path,
    review_tier: TierTarget,
    round_num: int,
    check_results: list[CheckResult],
    *,
    prior_findings: list[str] | None = None,
    elapsed_s: float = 0.0,
    since_sha: str = "",
) -> tuple[str, list[str], str, Path | None]:
    """Run read-only code review with 1 infra retry. Returns ('pass'|'fix'|'infra', findings, raw_output, log_path)."""
    st.status = "review"
    save_state(cfg.state_path, st)
    b_run, _, b_mod = st.executed_by.partition(":")
    exclude = (b_run, b_mod) if (cfg.review_require_different and b_mod) else None

    checks_summary = ", ".join(f"{c.name} ({c.duration_s}s)" for c in check_results)
    use_inc = round_num > 1 and bool(since_sha) and since_sha != head_sha(wt)
    prompt = _review_prompt(
        task, diff_text(wt, since_sha if use_inc else cfg.focus_branch), round_num,
        prior_findings=prior_findings, checks_summary=checks_summary,
        max_rounds=cfg.review_max_rounds, timeout_s=cfg.agent_timeout_s,
        elapsed_s=elapsed_s, incremental_from=since_sha if use_inc else "",
    )
    for try_idx in range(2):
        before = repo_snapshot(wt)
        rev = run_tier(cfg, review_tier, prompt, wt, readonly=True, task_id=task.id, exclude=exclude, invoke=run_agent)
        after = repo_snapshot(wt)
        no_cand = not rev.ok and rev.stderr.startswith("No distinct ")
        if not no_cand:
            st.reviewed_by = f"{rev.runner}:{rev.model}"
        log_path = save_run_log(
            cfg.state_path,
            task.id,
            "review",
            round_num,
            runner=rev.runner,
            model=rev.model,
            exit_code=rev.exit_code,
            duration_s=rev.duration_s,
            cost_usd=rev.cost_usd,
            prompt=prompt,
            stdout=rev.stdout,
            stderr=rev.stderr,
        )
        _record_cost(st, rev)
        if before != after:
            return "infra", ["[safety] Read-only code reviewer modified the worktree."], rev.stdout or rev.stderr, log_path

        out = (rev.stdout or "").strip()
        if rev.ok and _has_verdict(out):
            passed = _review_passed(out)
            categories, findings = ([], []) if passed else _extract_review_reasons(out)
            st.review_rounds = round_num
            log_event(
                cfg.state_path,
                "review.end",
                task=task.id,
                round=round_num,
                passed=passed,
                categories=categories,
                findings=findings,
                duration_s=rev.duration_s,
                runner=rev.runner,
                model=rev.model,
                cost_usd=rev.cost_usd,
            )
            return ("pass" if passed else "fix"), findings, out, log_path

        if try_idx == 0 and not no_cand:
            continue
        detail = (rev.stderr or rev.stdout or f"exit {rev.exit_code}").strip()[:240]
        log_event(
            cfg.state_path,
            "review.infra_error",
            task=task.id,
            round=round_num,
            exit_code=rev.exit_code,
            timed_out=rev.timed_out,
            duration_s=rev.duration_s,
            runner=rev.runner,
            model=rev.model,
            cost_usd=rev.cost_usd,
            error=detail,
        )
        return "infra", [f"Reviewer failed ({detail})"], detail, log_path
    return "infra", ["Reviewer failed"], "", None


def _rebase_and_verify_pr_branch(
    cfg: HarnessConfig,
    task: Task,
    wt: Path,
    branch: str,
    attempt: int,
) -> tuple[bool, list[CheckResult] | None, str]:
    """If remote focus_branch moved, rebase wt onto it, re-run checks, and push. Returns (ok, post_results, err)."""
    if not has_remote(cfg.root, cfg.pr_remote):
        return True, None, ""
    try:
        git(wt, "fetch", cfg.pr_remote, cfg.focus_branch)
    except GitError:
        return True, None, ""
    remote_ref = f"{cfg.pr_remote}/{cfg.focus_branch}"
    rebased_ok, moved, rebased_info = rebase_onto(wt, remote_ref)
    if not rebased_ok:
        return False, None, rebased_info
    if not moved:
        return True, None, ""
    post_ok, post_results = run_project_checks(cfg, wt, task.checks, artifacts_dir=cfg.artifacts_path / task.id)
    log_event(
        cfg.state_path,
        "checks.post_rebase",
        task=task.id,
        attempt=attempt,
        sha=rebased_info,
        ok=post_ok,
        steps=[{"name": c.name, "ok": c.ok, "duration_s": c.duration_s} for c in post_results],
    )
    if not post_ok:
        failed_names, detail = _format_check_failures(post_results)
        return False, post_results, f"Post-rebase check `{failed_names}` failed on {rebased_info[:8]}: {detail[:260]}"
    try:
        push_branch(wt, cfg.pr_remote, branch)
    except GitError as exc:
        return False, post_results, f"Post-rebase push failed: {str(exc)[:300]}"
    return True, post_results, ""


def _complete_pr_merge(
    cfg: HarnessConfig,
    task: Task | None,
    st: TaskState,
    wt: Path,
    *,
    files: list[str] | None = None,
    check_results: list[CheckResult | dict] | None = None,
    review_history: list[dict] | None = None,
    note_prefix: str = "Merged",
    approved: bool = False,
) -> tuple[bool, str]:
    """Remove worktree (restored on failure), merge the PR, sync local focus_branch, and record the outcome."""
    pre_sha = ""
    try:
        pre_sha = git(cfg.root, "rev-parse", cfg.focus_branch)
    except GitError:
        pass
    had_worktree = wt.exists()
    if had_worktree:  # git refuses to delete a branch that is checked out in a worktree
        remove_worktree(cfg.root, wt)
    mrg = merge_pr(cfg, st.pr_url)
    if not mrg.ok:
        if had_worktree:
            try:
                ensure_worktree(cfg.root, cfg.resolved_worktree_dir, st.id, cfg.focus_branch)
            except GitError:
                pass
        return False, mrg.error
    synced = sync_focus_branch(cfg.root, cfg.pr_remote, cfg.focus_branch)
    st.landed_commit = synced if synced != pre_sha else ""
    if st.landed_commit:
        maybe_advance_baseline(cfg, st, landed_commit=st.landed_commit, approved=approved)
    st.status = "done"
    st.gate_reason = ""
    st.protected_paths = []
    st.visual_gate_paths = []
    label = f"PR #{st.pr_number} ({st.pr_url})" if st.pr_number else st.pr_url
    st.note = f"{note_prefix} {label} onto {cfg.focus_branch}"
    if not synced:
        st.note += f" (local {cfg.focus_branch} not synced; pull it from {cfg.pr_remote})"
    save_state(cfg.state_path, st)
    record_merged_task_ledger(cfg, st, landed_commit=st.landed_commit)
    if task is not None:
        _write_pr_summary(cfg, task, st, files or [], check_results or [], review_history or [], protected_hits=[])
    log_event(
        cfg.state_path,
        "pr.merged",
        task=st.id,
        url=st.pr_url,
        number=st.pr_number,
        method=cfg.pr_merge_method,
        commit=st.landed_commit,
    )
    log_event(
        cfg.state_path,
        "task.done",
        task=st.id,
        pr_url=st.pr_url,
        pr_number=st.pr_number,
        commit=st.landed_commit,
    )
    return True, ""


def _is_primary_checkout_dirty_error(msg: str) -> bool:
    return msg.startswith("Primary repo ") and "uncommitted tracked changes" in msg


def _complete_local_merge(
    cfg: HarnessConfig,
    task: Task | None,
    st: TaskState,
    wt: Path,
    branch: str,
    *,
    files: list[str] | None = None,
    check_results: list[CheckResult | dict] | None = None,
    review_history: list[dict] | None = None,
    attempt: int = 1,
    note_prefix: str = "Merged",
    approved: bool = False,
) -> tuple[str, str, list[CheckResult | dict]]:
    """Locked rebase -> checks and inline eval if moved -> fast-forward.

    Returns ('done'|'recheck_fail'|'checkout'|'eval_gate'|'error', msg, checks).
    """
    final_checks = list(check_results or [])
    task_checks = task.checks if task is not None else []
    try:
        with merge_lock(cfg.state_path / "merge.lock"):
            if not is_clean(cfg.root, ignore_untracked=True):
                return "checkout", f"Primary repo {cfg.root} has uncommitted tracked changes; commit or stash first.", final_checks
            rebased_ok, moved, rebased_info = rebase_onto(wt, cfg.focus_branch)
            if not rebased_ok:
                return "error", rebased_info, final_checks
            if moved:
                post_ok, post_results = run_project_checks(
                    cfg, wt, task_checks, artifacts_dir=cfg.artifacts_path / st.id
                )
                log_event(
                    cfg.state_path,
                    "checks.post_rebase",
                    task=st.id,
                    attempt=attempt,
                    sha=rebased_info,
                    ok=post_ok,
                    steps=[{"name": c.name, "ok": c.ok, "duration_s": c.duration_s} for c in post_results],
                )
                if not post_ok:
                    log_path = _save_checks_log(cfg, st.id, attempt, post_results, suffix="rebase")
                    failed_names, detail = _format_check_failures(post_results)
                    msg = (
                        f"Post-rebase check(s) `{failed_names}` failed on {rebased_info[:8]} "
                        f"(after rebasing onto `{cfg.focus_branch}`):\n{detail}\n\n{_log_ref(log_path)}"
                    )
                    return "recheck_fail", msg, post_results
                final_checks = post_results
                eval_ok, eval_msg = rerun_inline_eval_after_rebase(
                    cfg, st, wt, attempt=max(1, st.attempts), approved=approved
                )
                if not eval_ok:
                    return "eval_gate", eval_msg, final_checks
            merged = fast_forward(cfg.root, wt, branch, cfg.focus_branch)
    except GitError as exc:
        return "error", str(exc), final_checks

    if not merged.ok:
        outcome = "checkout" if _is_primary_checkout_dirty_error(merged.error) else "error"
        return outcome, merged.error, final_checks

    st.status = "done"
    st.landed_commit = merged.commit
    maybe_advance_baseline(cfg, st, landed_commit=merged.commit, approved=approved)
    st.gate_reason = ""
    st.protected_paths = []
    st.visual_gate_paths = []
    st.note = f"{note_prefix} {merged.commit[:8]} onto {cfg.focus_branch}"
    save_state(cfg.state_path, st)
    record_merged_task_ledger(cfg, st, landed_commit=merged.commit)
    if task is not None:
        _write_pr_summary(cfg, task, st, files or [], final_checks, review_history or [], protected_hits=[])
    log_event(cfg.state_path, "task.done", task=st.id, commit=merged.commit)
    remove_worktree(cfg.root, wt)
    return "done", "", final_checks


def _gate_and_merge(
    cfg: HarnessConfig,
    task: Task,
    st: TaskState,
    wt: Path,
    branch: str,
    files: list[str],
    check_results: list[CheckResult],
    review_history: list[dict],
    *,
    approved_protected: bool = False,
    attempt: int = 1,
) -> tuple[str, TaskState, str]:
    """Apply inline eval + human gate and merge via PR or local fast-forward. Returns ('done'|'paused'|'retry_build', st, feedback)."""
    ev = run_inline_eval(cfg, task.id, attempt, wt)
    if ev is not None:
        st.eval_suite = ev.suite
        st.eval_verdict = ev.verdict
        st.eval_summary = ev.summary
        save_state(cfg.state_path, st)
    gate_reason, protected_hits, visual_hits, gate_note = _evaluate_human_gate(
        cfg,
        task,
        files,
        approved_protected=approved_protected,
        pr_url=st.pr_url if cfg.pr_enabled else "",
        eval_verdict=st.eval_verdict,
        eval_suite=st.eval_suite,
        eval_summary=st.eval_summary,
    )
    pr_title = f"{task.id}: {task.title}"

    if cfg.pr_enabled:
        if gate_reason:
            st.protected_paths = protected_hits if gate_reason == "protected" else []
            st.visual_gate_paths = visual_hits if gate_reason == "visual" else []
            pause_reason, pause_note = gate_reason, gate_note
        elif not cfg.pr_auto_merge:
            pause_reason = "manual"
            pause_note = (
                f"PR ready for human merge ({st.pr_url}). "
                f"Approve on Mission Control or `harness task approve {task.id}`."
            )
        else:
            pause_reason, pause_note = "", ""

        if pause_note:
            st.status = "needs-human"
            st.gate_reason = pause_reason
            st.note = pause_note
        summary_path = _write_pr_summary(
            cfg, task, st, files, check_results, review_history, protected_hits=protected_hits
        )
        upd = update_pr(cfg, st.pr_url, pr_title, summary_path)
        if not upd.ok:
            return "paused", _pause_for_human(cfg, st, f"PR update failed: {upd.error[:300]}"), ""
        log_event(cfg.state_path, "pr.updated", task=task.id, url=st.pr_url, number=st.pr_number, stage="post-review")
        if cfg.pr_draft:
            rdy = mark_pr_ready(cfg, st.pr_url)
            if not rdy.ok:
                return "paused", _pause_for_human(cfg, st, f"PR ready failed: {rdy.error[:300]}"), ""
            log_event(cfg.state_path, "pr.ready", task=task.id, url=st.pr_url, number=st.pr_number)

        if pause_note:
            return "paused", _pause_for_human(cfg, st, pause_note, reason=pause_reason), ""

        ok_rebase, post_res, rebase_err = _rebase_and_verify_pr_branch(cfg, task, wt, branch, attempt)
        if not ok_rebase:
            return "paused", _pause_for_human(cfg, st, rebase_err), ""
        ok_mrg, mrg_err = _complete_pr_merge(
            cfg,
            task,
            st,
            wt,
            files=files,
            check_results=post_res or check_results,
            review_history=review_history,
        )
        if not ok_mrg:
            return "paused", _pause_for_human(cfg, st, f"PR merge failed ({st.pr_url}): {mrg_err[:300]}"), ""
        return "done", st, ""

    if gate_reason:
        st.protected_paths = protected_hits if gate_reason == "protected" else []
        st.visual_gate_paths = visual_hits if gate_reason == "visual" else []
        st.status = "needs-human"
        st.gate_reason = gate_reason
        st.note = gate_note
        _write_pr_summary(cfg, task, st, files, check_results, review_history, protected_hits=protected_hits)
        return "paused", _pause_for_human(cfg, st, gate_note, reason=gate_reason), ""

    _write_pr_summary(cfg, task, st, files, check_results, review_history, protected_hits=protected_hits)
    outcome, msg, _final_checks = _complete_local_merge(
        cfg,
        task,
        st,
        wt,
        branch,
        files=files,
        check_results=check_results,
        review_history=review_history,
        attempt=attempt,
    )
    if outcome == "done":
        return "done", st, ""
    if outcome == "recheck_fail":
        return "retry_build", st, msg
    if outcome == "eval_gate":
        return "paused", _pause_for_human(cfg, st, msg, reason="eval"), ""
    if outcome == "checkout":
        note = f"{msg} Then run `harness task approve {task.id}`."
        return "paused", _pause_for_human(cfg, st, note, reason="checkout"), ""
    return "paused", _pause_for_human(cfg, st, msg), ""


def run_task(
    cfg: HarnessConfig,
    task: Task,
    *,
    approved_protected: bool = False,
    force: bool = False,
) -> TaskState:
    """Execute one task end-to-end: [ticket review ->] worktree -> build -> checks -> cross-model review -> merge."""
    with task_lock(cfg.state_path, task.id):
        st = load_state(cfg.state_path, task.id)
        if st.status == "done" and not force:
            raise ValueError(f"Task {task.id} is already done (pass --force to re-run).")

        if cfg.require_ticket_review and not force and not ticket_review_current(task, st):
            passed, findings, _ = review_and_revise_ticket(cfg, task)
            st = load_state(cfg.state_path, task.id)
            if not passed:
                summary = "; ".join(findings[:3]) or "revise ticket before running"
                return _pause_for_human(cfg, st, f"Ticket review failed: {summary[:300]}", reason="escalation")
            if task.path and task.path.is_file():
                task = parse_task_file(task.path)

        build_tier = _pick_tier(cfg, "build")
        review_tier = cfg.tiers.get("review")
        if review_tier and cfg.review_require_different:
            if not any((b.runner, b.model) != (r.runner, r.model) for b in build_tier.candidates for r in review_tier.candidates):
                raise ValueError("review tier must use a different runner or model than build tier")

        if cfg.pr_enabled:
            sync_focus_branch(cfg.root, cfg.pr_remote, cfg.focus_branch)
        wt, branch = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, task.id, cfg.focus_branch)
        st.branch = branch
        st.status = "running"
        st.gate_reason = ""
        st.protected_paths = []
        st.visual_gate_paths = []
        st.eval_suite = ""
        st.eval_verdict = ""
        st.eval_summary = ""
        st.note = ""
        save_state(cfg.state_path, st)
        log_event(cfg.state_path, "task.start", task=task.id, branch=branch)

        t_start = time.monotonic()
        feedback = ""
        prior_findings: list[str] = []
        review_history: list[dict] = []
        review_rounds = 0
        last_review_sha = ""
        build_failures = 0

        for attempt in range(1, cfg.build_max_attempts + cfg.review_max_rounds + 1):
            st.attempts = attempt
            save_state(cfg.state_path, st)

            prompt = _build_prompt(
                cfg, task, feedback,
                human_feedback=st.human_feedback, attempt=attempt,
                build_failures=build_failures, review_rounds=review_rounds,
                elapsed_s=round(time.monotonic() - t_start, 1),
            )
            res = run_tier(cfg, build_tier, prompt, wt, readonly=False, task_id=task.id, invoke=run_agent)
            st.executed_by = f"{res.runner}:{res.model}"
            log_path = save_run_log(
                cfg.state_path,
                task.id,
                "build",
                attempt,
                runner=res.runner,
                model=res.model,
                exit_code=res.exit_code,
                duration_s=res.duration_s,
                cost_usd=res.cost_usd,
                prompt=prompt,
                stdout=res.stdout,
                stderr=res.stderr,
            )
            _record_cost(st, res)
            log_event(
                cfg.state_path,
                "build.end",
                task=task.id,
                attempt=attempt,
                ok=res.ok,
                duration_s=res.duration_s,
                runner=res.runner,
                model=res.model,
                cost_usd=res.cost_usd,
                log=log_path.name,
            )
            if not res.ok:
                if is_quota_error(res):
                    detail = (res.stderr or res.stdout or f"exit {res.exit_code}").strip()[:240]
                    return _pause_for_human(cfg, st, f"Build paused (quota/rate limit): {detail}", reason="infra")
                build_failures += 1
                excerpt = (res.stderr or res.stdout)[-2000:].rstrip()
                feedback = f"Build agent exited {res.exit_code}:\n{excerpt}\n\n{_log_ref(log_path)}"
                if build_failures >= cfg.build_max_attempts:
                    return _pause_for_human(cfg, st, f"Build failed {build_failures} times: {feedback[:300]}")
                continue

            if not is_clean(wt):
                build_failures += 1
                dirty = git(wt, "status", "--short", check=False)
                feedback = (
                    "Worktree has uncommitted/untracked files. Please commit or remove them:\n"
                    f"{dirty[:1000]}"
                )
                if build_failures >= cfg.build_max_attempts:
                    return _pause_for_human(cfg, st, f"Worktree still dirty after {build_failures} attempts: {dirty[:200]}")
                continue

            files = changed_files(wt, cfg.focus_branch)
            if not files:
                return _pause_for_human(cfg, st, "Builder exited cleanly but made no commits.")

            checks_ok, check_results = run_project_checks(
                cfg, wt, task.checks, artifacts_dir=cfg.artifacts_path / task.id
            )
            log_event(
                cfg.state_path,
                "checks.end",
                task=task.id,
                attempt=attempt,
                ok=checks_ok,
                steps=[{"name": c.name, "ok": c.ok, "duration_s": c.duration_s} for c in check_results],
            )
            if not checks_ok:
                build_failures += 1
                log_path = _save_checks_log(cfg, task.id, attempt, check_results)
                failed_names, detail = _format_check_failures(check_results)
                feedback = f"{detail}\n\n{_log_ref(log_path)}"
                if build_failures >= cfg.build_max_attempts:
                    tail = _trim_output(detail, 300)
                    return _pause_for_human(
                        cfg, st, f"Checks still red (`{failed_names}`, see {log_path.name}): {tail}"
                    )
                continue

            if cfg.pr_enabled:
                pr_err = _sync_draft_pr(cfg, task, st, wt, branch, files, check_results, review_history, attempt)
                if pr_err:
                    return _pause_for_human(cfg, st, pr_err)

            if review_tier:
                skip_rev, skip_reason = (False, "") if review_rounds else _should_skip_review(cfg, task, wt, files)
                if skip_rev:
                    log_event(cfg.state_path, "review.skipped", task=task.id, reason=skip_reason, files=len(files))
                else:
                    next_round = review_rounds + 1
                    outcome, findings, raw_out, review_log = _run_code_review(
                        cfg, task, st, wt, review_tier, next_round, check_results,
                        prior_findings=prior_findings, elapsed_s=round(time.monotonic() - t_start, 1),
                        since_sha=last_review_sha,
                    )
                    if outcome == "infra":
                        return _pause_for_human(cfg, st, f"Reviewer error: {findings[0][:260]}", reason="infra")
                    review_rounds = next_round
                    passed = outcome == "pass"
                    review_history.append({"round": review_rounds, "passed": passed, "findings": findings})
                    if not passed:
                        if review_rounds >= cfg.review_max_rounds:
                            summary = "; ".join(findings[:2]) or "review did not pass"
                            note = f"Review failed {review_rounds} rounds (human review required): {summary[:260]}"
                            st.status = "needs-human"
                            st.note = note
                            _write_pr_summary(cfg, task, st, files, check_results, review_history)
                            return _pause_for_human(cfg, st, note)
                        last_review_sha = head_sha(wt)
                        prior_findings = findings
                        ref = f"\n\n{_log_ref(review_log)}" if review_log else ""
                        feedback = f"Review round {review_rounds} findings:\n{raw_out[-3000:]}{ref}"
                        st.status = "running"
                        save_state(cfg.state_path, st)
                        continue

            status, st, retry_fb = _gate_and_merge(
                cfg,
                task,
                st,
                wt,
                branch,
                files,
                check_results,
                review_history,
                approved_protected=approved_protected,
                attempt=attempt,
            )
            if status in ("done", "paused"):
                return st
            build_failures += 1
            feedback = retry_fb
            if build_failures >= cfg.build_max_attempts:
                return _pause_for_human(cfg, st, retry_fb[:300])
            st.status = "running"
            save_state(cfg.state_path, st)

        return _pause_for_human(cfg, st, "Exceeded maximum build/review iterations.")


def land_task(
    cfg: HarnessConfig,
    task: Task,
    *,
    approved_protected: bool = False,
) -> TaskState:
    """Run checks -> independent review -> 3-tier gate -> auto-merge (PR or local) on an existing worktree."""
    with task_lock(cfg.state_path, task.id):
        st = load_state(cfg.state_path, task.id)
        wt = cfg.resolved_worktree_dir / task.id
        if not wt.exists():
            return _pause_for_human(cfg, st, f"No worktree found at {wt}", reason="escalation")
        branch = st.branch or current_branch(wt)
        st.branch = branch
        if not is_clean(wt):
            return _pause_for_human(cfg, st, "Worktree has uncommitted changes; commit before landing.", reason="escalation")

        files = changed_files(wt, cfg.focus_branch)
        if not files:
            return _pause_for_human(cfg, st, "Worktree has no commits ahead of focus branch.", reason="escalation")

        st.status = "running"
        st.gate_reason = ""
        st.protected_paths = []
        st.visual_gate_paths = []
        st.eval_suite = ""
        st.eval_verdict = ""
        st.eval_summary = ""
        st.note = ""
        save_state(cfg.state_path, st)
        log_event(cfg.state_path, "task.land.start", task=task.id, branch=branch)
        t_start = time.monotonic()

        checks_ok, check_results = run_project_checks(
            cfg, wt, task.checks, artifacts_dir=cfg.artifacts_path / task.id
        )
        log_event(
            cfg.state_path,
            "checks.end",
            task=task.id,
            attempt=st.attempts or 1,
            ok=checks_ok,
            steps=[{"name": c.name, "ok": c.ok, "duration_s": c.duration_s} for c in check_results],
        )
        if not checks_ok:
            log_path = _save_checks_log(cfg, task.id, st.attempts or 1, check_results)
            failed_names, detail = _format_check_failures(check_results)
            tail = _trim_output(detail, 300)
            return _pause_for_human(
                cfg, st, f"Checks red (`{failed_names}`, see {log_path.name}): {tail}", reason="escalation"
            )

        review_history: list[dict] = []
        if cfg.pr_enabled:
            pr_err = _sync_draft_pr(cfg, task, st, wt, branch, files, check_results, review_history, st.attempts or 1)
            if pr_err:
                return _pause_for_human(cfg, st, pr_err)

        review_tier = cfg.tiers.get("review")
        if review_tier:
            skip_rev, skip_reason = _should_skip_review(cfg, task, wt, files)
            if skip_rev:
                log_event(cfg.state_path, "review.skipped", task=task.id, reason=skip_reason, files=len(files))
            else:
                next_round = st.review_rounds + 1
                outcome, findings, _raw, _log = _run_code_review(
                    cfg, task, st, wt, review_tier, next_round, check_results,
                    elapsed_s=round(time.monotonic() - t_start, 1),
                )
                if outcome == "infra":
                    return _pause_for_human(cfg, st, f"Reviewer error: {findings[0][:260]}", reason="infra")
                passed = outcome == "pass"
                review_history.append({"round": next_round, "passed": passed, "findings": findings})
                if not passed:
                    summary = "; ".join(findings[:2]) or "review did not pass"
                    note = f"Review requested fixes: {summary[:260]}"
                    st.status = "needs-human"
                    st.gate_reason = "escalation"
                    st.note = note
                    _write_pr_summary(cfg, task, st, files, check_results, review_history)
                    return _pause_for_human(cfg, st, note, reason="escalation")

        status, st, retry_fb = _gate_and_merge(
            cfg,
            task,
            st,
            wt,
            branch,
            files,
            check_results,
            review_history,
            approved_protected=approved_protected,
            attempt=st.attempts or 1,
        )
        if status == "retry_build":
            return _pause_for_human(cfg, st, retry_fb[:300])
        return st


def approve_task(cfg: HarnessConfig, tid: str, *, force: bool = False) -> tuple[bool, TaskState, str]:
    """Approve a paused task and merge via PR or locked rebase/re-check/fast-forward."""
    with task_lock(cfg.state_path, tid):
        st = load_state(cfg.state_path, tid)
        if st.status != "needs-human" and not force:
            return False, st, f"Task {tid} is `{st.status}`, not `needs-human` (pass --force to override)."
        if st.gate_reason in ("escalation", "infra") and not force:
            return (
                False,
                st,
                f"Task {tid} paused for `{st.gate_reason}` (checks/review/infra failure). "
                "Use Request Changes or re-run, or pass --force to override.",
            )

        task = next((t for t in list_tasks(cfg.tasks_path) if t.id == tid), None)
        wt = cfg.resolved_worktree_dir / tid
        files = changed_files(wt, cfg.focus_branch) if wt.exists() else []
        if force:
            log_event(cfg.state_path, "task.approve_forced", task=tid, gate_reason=st.gate_reason, status=st.status)

        checks, review_history = latest_task_verification(cfg.state_path / "events.jsonl", tid)
        if cfg.pr_enabled and st.pr_url:
            if task is not None and st.branch and wt.exists():
                ok, post_res, err = _rebase_and_verify_pr_branch(cfg, task, wt, st.branch, max(1, st.attempts))
                if not ok:
                    return False, _pause_for_human(cfg, st, err[:300], reason="escalation"), err
                checks = post_res or checks
            ok, err = _complete_pr_merge(
                cfg,
                task,
                st,
                wt,
                files=files,
                check_results=checks,
                review_history=review_history,
                note_prefix="Approved & merged",
                approved=True,
            )
            if not ok:
                return False, st, err
            return True, st, ""

        if not st.branch or not wt.exists():
            return False, st, "No active worktree to approve/merge."

        outcome, msg, _checks = _complete_local_merge(
            cfg,
            task,
            st,
            wt,
            st.branch,
            files=files,
            check_results=checks,
            review_history=review_history,
            attempt=max(1, st.attempts),
            note_prefix="Approved & merged",
            approved=st.gate_reason != "checkout",  # a clean checkout is not an eval approval
        )
        if outcome == "eval_gate":
            _pause_for_human(cfg, st, msg, reason="eval")
        elif outcome in ("recheck_fail", "error"):
            # The branch may already be rebased, so another plain approve would skip the red checks.
            _pause_for_human(cfg, st, msg[:300], reason="escalation")
        if outcome != "done":
            return False, st, msg
        return True, st, ""


def request_changes(cfg: HarnessConfig, tid: str, feedback: str, *, rerun: bool = False) -> TaskState:
    """Record human feedback and move task back to ready."""
    st = load_state(cfg.state_path, tid)
    st.human_feedback.append(feedback)
    st.status = "ready"
    st.gate_reason = ""
    st.protected_paths = []
    st.visual_gate_paths = []
    st.note = f"Changes requested: {feedback[:180]}"
    save_state(cfg.state_path, st)
    log_event(cfg.state_path, "task.changes_requested", task=tid, feedback=feedback[:300], rerun=rerun)
    return st


def deps_met(cfg: HarnessConfig, task: Task) -> bool:
    for dep in task.depends_on:
        if load_state(cfg.state_path, dep).status != "done":
            return False
    return True


def _recover_crashed_tasks(cfg: HarnessConfig) -> None:
    """Move tasks stuck in running/review with a dead lock PID to needs-human so they don't wedge."""
    for task in list_tasks(cfg.tasks_path):
        st = load_state(cfg.state_path, task.id)
        if st.status not in ("running", "review"):
            continue
        lp = task_lock_path(cfg.state_path, task.id)
        if is_lock_stale(lp):
            try:
                lp.unlink(missing_ok=True)
            except OSError:
                pass
            _pause_for_human(
                cfg,
                st,
                f"Recovered from crashed `{st.status}` run (worker process no longer alive).",
                reason="infra",
            )


def tick_once(cfg: HarnessConfig) -> list[TaskState]:
    """Recover crashed tasks, advance draft tickets (when auto-revise is on), and run ready tasks."""
    if is_paused(cfg.state_path):
        log_event(cfg.state_path, "tick.paused")
        return []
    _recover_crashed_tasks(cfg)
    if cfg.require_ticket_review and cfg.auto_revise_ticket:
        reviewed = 0
        for task in list_tasks(cfg.tasks_path):
            if reviewed >= cfg.concurrency:
                break
            st = load_state(cfg.state_path, task.id)
            if st.status != "draft":
                continue
            reviewed += 1
            if ticket_review_current(task, st):
                passed = True
            else:
                passed, _, _ = review_and_revise_ticket(cfg, task, auto_revise=True)
            st = load_state(cfg.state_path, task.id)
            if passed:
                st.status = "ready"
                st.note = ""
                save_state(cfg.state_path, st)
            else:
                summary = "; ".join(st.ticket_findings[:2]) or "revise ticket"
                _pause_for_human(
                    cfg,
                    st,
                    f"Ticket review failed after {cfg.ticket_review_max_rounds} revision round(s): {summary[:240]}",
                )
    ran: list[TaskState] = []
    seen: set[str] = set()
    while len(ran) < cfg.concurrency:
        remaining = cfg.concurrency - len(ran)
        wave = [
            t
            for t in list_tasks(cfg.tasks_path)
            if t.id not in seen
            and load_state(cfg.state_path, t.id).status == "ready"
            and deps_met(cfg, t)
        ][:remaining]
        if not wave:
            break
        seen.update(t.id for t in wave)
        if len(wave) == 1:
            ran.append(run_task(cfg, wave[0]))
        else:
            with ThreadPoolExecutor(max_workers=len(wave)) as pool:
                ran.extend(pool.map(lambda t: run_task(cfg, t), wave))
    log_event(cfg.state_path, "tick.end", ran=len(ran))
    return ran
