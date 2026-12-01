"""Core orchestration loop: worktree -> build -> checks -> cross-model review -> merge."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import time

from .config import CheckSpec, HarnessConfig, TierTarget
from .git_ops import (
    GitError,
    changed_files,
    current_branch,
    diff_text,
    ensure_worktree,
    fast_forward,
    is_clean,
    match_protected,
    merge_lock,
    push_branch,
    rebase_onto,
    remove_worktree,
)
from .pr_ops import create_pr, mark_pr_ready, merge_pr, update_pr
from .runners import RunResult, run_agent
from .tasks import (
    Task,
    TaskState,
    is_paused,
    list_tasks,
    load_state,
    log_event,
    parse_task_file,
    render_pr_summary,
    save_pr_summary,
    save_state,
    task_digest,
    ticket_review_current,
    validate_task_template,
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    output: str
    duration_s: float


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
    """Run all enabled checks from harness.toml plus any task-specific checks.

    Checks marked `continue_on_fail = true` batch their failures together so builders can
    fix all fast static errors in a single attempt; heavy checks (`continue_on_fail = false`)
    are skipped once any prior check has failed.
    """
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
        try:
            proc = subprocess.run(
                spec.command,
                cwd=str(run_cwd),
                env=env,
                shell=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=spec.timeout_s,
            )
            out = _trim_output(((proc.stdout or "") + "\n" + (proc.stderr or "")).strip())
            res = CheckResult(spec.name, proc.returncode == 0, out, round(time.monotonic() - t0, 2))
        except subprocess.TimeoutExpired:
            res = CheckResult(spec.name, False, f"Timed out after {spec.timeout_s}s", round(time.monotonic() - t0, 2))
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


def _build_prompt(
    cfg: HarnessConfig,
    task: Task,
    feedback: str = "",
    *,
    human_feedback: list[str] | None = None,
) -> str:
    docs = ", ".join(cfg.docs) if cfg.docs else "AGENTS.md"
    enabled_checks = [c.name for c in cfg.checks if not c.gpu or cfg.gpu_checks_enabled]
    if task.checks:
        enabled_checks.extend(f"task-check-{i}" for i in range(1, len(task.checks) + 1))
    parts = [
        f"You are working on task {task.id}: {task.title}",
        f"Project: {cfg.project_name} (read {docs} first).",
        "",
        "## Task Specification",
        task.body,
        "",
        "## Guardrails",
        "- Keep changes minimal, simple, and test-first (add/update tests for behavior changes).",
        f"- Automated checks that must pass: {', '.join(enabled_checks) or '(none)'}.",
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
) -> str:
    scope = (
        "This is a re-review. Verify ONLY whether the prior blockers below are resolved "
        "and that the fix introduced no new bugs. Do NOT open unrelated nitpicks.\n"
        "Prior blockers:\n" + "\n".join(f"- {f}" for f in prior_findings) + "\n\n"
        if round_num > 1 and prior_findings
        else "Review ONLY this task's diff against the task specification. Ignore unrelated code.\n"
    )
    checks_line = f"Automated checks passed: {checks_summary}\n\n" if checks_summary else ""
    return (
        f"Review round {round_num} for task {task.id}: {task.title}\n"
        "You are read-only. Do NOT edit files or commit.\n"
        f"{scope}"
        f"{checks_line}"
        "Only block on real defects (bugs, unmet criteria, missing tests, safety/lifetime issues, bloat). "
        "Output either `VERDICT: PASS` on its own line, or `VERDICT: FIX` followed by concrete "
        "`[category] file:line description` blockers where category is one of "
        "`bug`, `missing-test`, `criteria`, `bloat`, `style`, `safety`, `other`.\n\n"
        f"## Task Specification\n{task.body}\n\n"
        f"## Diff\n```diff\n{diff}\n```\n"
    )


def _review_passed(output: str) -> bool:
    if re.search(r"^\s*VERDICT:\s*(FIX|REVISE)\b", output, re.IGNORECASE | re.MULTILINE):
        return False
    return bool(re.search(r"^\s*VERDICT:\s*PASS\b", output, re.IGNORECASE | re.MULTILINE))


def _ticket_review_prompt(cfg: HarnessConfig, task: Task, rules_text: str = "") -> str:
    docs = ", ".join(cfg.docs) if cfg.docs else "AGENTS.md"
    protected = ", ".join(cfg.protected) if cfg.protected else "(none)"
    checks = ", ".join(c.name for c in cfg.checks) or "(none)"
    rules_block = f"\n## Project Ticket Ruleset ({cfg.ticket_rules})\n{rules_text.strip()}\n" if rules_text.strip() else ""
    return (
        f"Pre-build ticket review for task {task.id}: {task.title}\n"
        f"Project: {cfg.project_name} (key docs: {docs}).\n"
        "You are a read-only ticket reviewer running BEFORE any builder starts. Do NOT edit files or commit.\n"
        "Inspect the actual codebase (especially the listed `Files to read` and related modules) before judging.\n\n"
        "Evaluate this ticket on:\n"
        "1. **Already exists / minimal change**: Does this capability already exist in the repo? "
        "Is the ticket proposing a brand-new system when extending or altering an existing module solves it?\n"
        "2. **Definition of done & scope**: Are `Done when` items concrete, observable, and falsifiable? "
        "Is `Out of scope` bounded?\n"
        "3. **Test plan**: Are the tests/checks real, accurate to this repo's actual tools/tests, and actionable?\n"
        "4. **Robustness & second-order effects**: What breaks, degrades, leaks, or creates hidden coupling after this lands?\n"
        "5. **Safety & rules**: Does it respect protected paths, existing decisions, and the project ruleset?\n\n"
        f"Configured automated checks: {checks}\n"
        f"Protected paths: {protected}\n"
        f"{rules_block}\n"
        "Only block on real specification flaws (not minor wording preferences). "
        "Output either `VERDICT: PASS` on its own line, or `VERDICT: REVISE` followed by concrete "
        "`[category] description` blockers where category is one of "
        "`already-exists`, `scope`, `done-when`, `testing`, `robustness`, `safety`, `template`, `other`.\n\n"
        f"## Ticket ({task.id})\n"
        f"Title: {task.title}\n"
        f"Brief: {task.brief or '(none)'}\n"
        f"Depends on: {', '.join(task.depends_on) or '(none)'}\n"
        f"Extra checks: {', '.join(task.checks) or '(none)'}\n\n"
        f"{task.body}\n"
    )


def review_ticket(cfg: HarnessConfig, task: Task) -> tuple[bool, list[str], str]:
    """Review a task specification before build: fast template check + read-only codebase review."""
    st = load_state(cfg.state_path, task.id)
    digest = task_digest(task)

    template_issues = validate_task_template(task)
    if template_issues:
        st.ticket_review = "revise"
        st.ticket_digest = digest
        st.ticket_findings = template_issues[:5]
        st.note = f"Ticket template needs work ({len(template_issues)} issue(s))"
        save_state(cfg.state_path, st)
        log_event(
            cfg.state_path,
            "ticket_review.end",
            task=task.id,
            passed=False,
            stage="template",
            categories=["template"],
            findings=st.ticket_findings,
        )
        return False, st.ticket_findings, "\n".join(st.ticket_findings)

    tier = cfg.tiers.get("review") or cfg.tiers.get("fast")
    if tier is None:
        raise ValueError("Missing [tiers.review] (or [tiers.fast]) in harness.toml for ticket review")

    rules_text = ""
    if cfg.ticket_rules:
        rules_path = (cfg.root / cfg.ticket_rules).resolve()
        if not rules_path.is_file():
            raise ValueError(f"Configured review.ticket_rules not found: {cfg.ticket_rules}")
        rules_text = rules_path.read_text(encoding="utf-8")

    rev = run_agent(
        cfg.runners[tier.runner],
        tier.model,
        _ticket_review_prompt(cfg, task, rules_text),
        cfg.root,
        readonly=True,
    )
    _record_cost(st, rev)
    out = (rev.stdout or rev.stderr or "").strip()
    passed = rev.ok and _review_passed(out)
    categories, findings = ([], []) if passed else _extract_review_reasons(out)
    if not passed and not findings:
        findings = [f"Ticket reviewer exited {rev.exit_code} without VERDICT: PASS"]
        categories = ["other"]

    st.ticket_review = "pass" if passed else "revise"
    st.ticket_digest = digest
    st.ticket_findings = findings
    st.note = "Ticket review passed" if passed else f"Ticket needs revision ({len(findings)} blocker(s))"
    save_state(cfg.state_path, st)
    log_event(
        cfg.state_path,
        "ticket_review.end",
        task=task.id,
        passed=passed,
        stage="agent",
        categories=categories,
        findings=findings,
        duration_s=rev.duration_s,
        runner=rev.runner,
        model=rev.model,
        cost_usd=rev.cost_usd,
    )
    return passed, findings, out


def _ticket_revise_prompt(
    cfg: HarnessConfig, task: Task, findings: list[str], revise_round: int
) -> str:
    docs = ", ".join(cfg.docs) if cfg.docs else "AGENTS.md"
    target = str(task.path) if task.path else f"{cfg.tasks_dir}/{task.id}.md"
    blockers = "\n".join(f"- {f}" for f in findings) or "- Address ticket review feedback."
    return (
        f"Ticket revision round {revise_round} for task {task.id}: {task.title}\n"
        f"Project: {cfg.project_name} (key docs: {docs}).\n"
        f"Edit ONLY the ticket file `{target}` to address the findings below. "
        "Do NOT edit any source/code files and do NOT create git commits.\n"
        "Preserve the `+++ ... +++` TOML frontmatter and the two-part Markdown template "
        "(`## Summary`, `## Source`, `## Done when`, `## Out of scope`, and "
        "`<details><summary>Agent Context</summary>` with `## Files to read`, `## Test plan`, `## Evidence`).\n"
        "Inspect the codebase if needed so paths, scope, and test commands are accurate.\n\n"
        f"## Review Findings to Fix\n{blockers}\n\n"
        f"## Current Ticket ({task.id})\n{task.body}\n"
    )


def review_and_revise_ticket(
    cfg: HarnessConfig,
    task: Task,
    *,
    auto_revise: bool | None = None,
) -> tuple[bool, list[str], str]:
    """Run ticket review and optionally auto-revise up to `cfg.ticket_review_max_rounds`."""
    current = task
    passed, findings, out = review_ticket(cfg, current)
    do_revise = cfg.auto_revise_ticket if auto_revise is None else auto_revise
    if passed or not do_revise or current.path is None:
        return passed, findings, out

    reviser_tier = cfg.tiers.get("fast") or cfg.tiers.get("build")
    if reviser_tier is None:
        raise ValueError("Missing [tiers.fast] (or [tiers.build]) in harness.toml for ticket revision")

    for revise_round in range(1, cfg.ticket_review_max_rounds + 1):
        rev_res = run_agent(
            cfg.runners[reviser_tier.runner],
            reviser_tier.model,
            _ticket_revise_prompt(cfg, current, findings, revise_round),
            cfg.root,
            readonly=False,
            extra_env=cfg.loop_env,
        )
        st = load_state(cfg.state_path, current.id)
        _record_cost(st, rev_res)
        save_state(cfg.state_path, st)

        parse_err = ""
        if rev_res.ok:
            try:
                current = parse_task_file(current.path)
            except ValueError as exc:
                parse_err = str(exc)

        ev_extra = {"error": parse_err} if parse_err else {}
        log_event(
            cfg.state_path,
            "ticket_review.revise",
            task=current.id,
            round=revise_round,
            ok=rev_res.ok and not parse_err,
            duration_s=rev_res.duration_s,
            runner=rev_res.runner,
            model=rev_res.model,
            cost_usd=rev_res.cost_usd,
            **ev_extra,
        )
        if not rev_res.ok:
            findings = [f"[other] Ticket reviser exited {rev_res.exit_code}", *findings][:5]
            break
        if parse_err:
            findings = [f"[template] Ticket reviser produced invalid frontmatter: {parse_err}"]
            break

        passed, findings, out = review_ticket(cfg, current)
        if passed:
            return True, [], out

    st = load_state(cfg.state_path, current.id)
    st.ticket_review = "revise"
    st.ticket_findings = findings
    st.note = (
        f"Ticket review failed after {cfg.ticket_review_max_rounds} revision round(s) "
        f"({len(findings)} blocker(s))"
    )
    save_state(cfg.state_path, st)
    return False, findings, out


_REASON_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("missing-test", ("test", "coverage", "assert", "regression")),
    ("safety", ("unwrap", "panic", "crash", "leak", "security", "unsafe", "injection")),
    ("bloat", ("bloat", "unused", "dead", "over-engineer", "duplicate", "redundant")),
    ("criteria", ("criteria", "requirement", "missing", "spec")),
    ("style", ("format", "lint", "naming", "doc", "comment", "clippy")),
    ("bug", ("bug", "wrong", "broken", "fail", "error", "edge case", "race")),
)


def _extract_review_reasons(output: str) -> tuple[list[str], list[str]]:
    """Extract categorized rejection reasons and concise finding lines from a FIX/REVISE review."""
    tagged: list[tuple[str, str]] = []
    fallback: list[tuple[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip().lstrip("-* ").strip()
        if not line or line.upper().startswith("VERDICT:"):
            continue
        clean = re.sub(r"^\*\*(\[[a-z-]+\])\*\*", r"\1", line, flags=re.IGNORECASE)
        m = re.match(r"^\[([a-z-]+)\]\s*", clean, re.IGNORECASE)
        if m:
            tagged.append((m.group(1).lower(), clean[:300]))
        else:
            low = clean.lower()
            cat = "other"
            for cand, words in _REASON_HINTS:
                if any(w in low for w in words):
                    cat = cand
                    break
            fallback.append((cat, clean[:300]))
    picked = (tagged or fallback)[:5]
    return sorted({c for c, _ in picked}), [f for _, f in picked]


def _record_cost(st: TaskState, res: RunResult) -> None:
    if res.cost_usd is not None:
        st.cost_usd += res.cost_usd


def _write_pr_summary(
    cfg: HarnessConfig,
    task: Task,
    st: TaskState,
    files: list[str],
    check_results: list[CheckResult],
    review_history: list[dict],
    protected_hits: list[str] | None = None,
) -> Path:
    checks = [{"name": c.name, "ok": c.ok, "duration_s": c.duration_s} for c in check_results]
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
) -> tuple[str, list[str], list[str], str]:
    """Classify post-review human gate: protected (Tier 3) > visual/manual (Tier 2) > auto-merge (Tier 1)."""
    protected_hits = match_protected(files, cfg.protected)
    visual_hits = match_protected(files, cfg.visual_gate_paths)
    pr_hint = f"Review PR {pr_url} and approve" if pr_url else "Approve"
    if protected_hits and not approved_protected:
        note = (
            f"Touches protected paths ({', '.join(protected_hits)}). "
            f"{pr_hint} on Mission Control or `harness task approve {task.id}`."
        )
        return "protected", protected_hits, visual_hits, note
    if (visual_hits or task.human_gate) and not approved_protected:
        reason = task.human_gate if task.human_gate in ("visual", "manual") else "visual"
        if visual_hits:
            detail = f"Touches visual/feel paths ({', '.join(visual_hits)})."
        else:
            detail = f"Marked for {reason} review (`human_gate = {reason}`)."
        note = f"{detail} {pr_hint} on Mission Control or `harness task approve {task.id}`."
        return reason, protected_hits, visual_hits, note
    return "", protected_hits, visual_hits, ""


def run_task(
    cfg: HarnessConfig,
    task: Task,
    *,
    approved_protected: bool = False,
    force: bool = False,
) -> TaskState:
    """Execute one task end-to-end: [ticket review ->] worktree -> build -> checks -> cross-model review -> merge."""
    st = load_state(cfg.state_path, task.id)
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
        if (review_tier.runner, review_tier.model) == (build_tier.runner, build_tier.model):
            raise ValueError("review tier must use a different runner or model than build tier")

    wt, branch = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, task.id, cfg.focus_branch)
    st.branch = branch
    st.status = "running"
    st.gate_reason = ""
    st.protected_paths = []
    st.visual_gate_paths = []
    st.note = ""
    save_state(cfg.state_path, st)
    log_event(cfg.state_path, "task.start", task=task.id, branch=branch)

    feedback = ""
    prior_findings: list[str] = []
    review_history: list[dict] = []
    review_rounds = 0
    build_failures = 0

    for attempt in range(1, cfg.build_max_attempts + cfg.review_max_rounds + 1):
        st.attempts = attempt
        st.executed_by = f"{build_tier.runner}:{build_tier.model}"
        save_state(cfg.state_path, st)

        res = run_agent(
            cfg.runners[build_tier.runner],
            build_tier.model,
            _build_prompt(cfg, task, feedback, human_feedback=st.human_feedback),
            wt,
            readonly=False,
            extra_env=cfg.loop_env,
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
        )
        if not res.ok:
            build_failures += 1
            feedback = f"Build agent exited {res.exit_code}:\n{(res.stderr or res.stdout)[-2000:]}"
            if build_failures >= cfg.build_max_attempts:
                return _pause_for_human(cfg, st, f"Build failed {build_failures} times: {feedback[:300]}")
            continue

        if not is_clean(wt):
            feedback = "Worktree has uncommitted files. Please commit your changes on this branch."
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
            failed_names, detail = _format_check_failures(check_results)
            feedback = detail
            if build_failures >= cfg.build_max_attempts:
                return _pause_for_human(cfg, st, f"Checks still red (`{failed_names}`): {detail[:300]}")
            continue

        pr_title = f"{task.id}: {task.title}"
        if cfg.pr_enabled:
            summary_path = _write_pr_summary(cfg, task, st, files, check_results, review_history)
            try:
                push_branch(wt, cfg.pr_remote, branch)
            except GitError as exc:
                return _pause_for_human(cfg, st, f"Push failed: {str(exc)[:300]}")
            if not st.pr_url:
                pr = create_pr(cfg, branch, pr_title, summary_path, draft=cfg.pr_draft)
                if not pr.ok:
                    return _pause_for_human(cfg, st, f"PR creation failed: {pr.error[:300]}")
                st.pr_url = pr.url
                st.pr_number = pr.number
                save_state(cfg.state_path, st)
                log_event(
                    cfg.state_path,
                    "pr.created",
                    task=task.id,
                    url=pr.url,
                    number=pr.number,
                    draft=cfg.pr_draft,
                )
            else:
                upd = update_pr(cfg, st.pr_url, pr_title, summary_path)
                if not upd.ok:
                    return _pause_for_human(cfg, st, f"PR update failed: {upd.error[:300]}")
                log_event(
                    cfg.state_path,
                    "pr.updated",
                    task=task.id,
                    url=st.pr_url,
                    number=st.pr_number,
                    attempt=attempt,
                )

        # Cross-model review (never auto-merge an unreviewed fix after max_rounds)
        if review_tier:
            review_rounds += 1
            st.status = "review"
            st.review_rounds = review_rounds
            st.reviewed_by = f"{review_tier.runner}:{review_tier.model}"
            save_state(cfg.state_path, st)

            checks_summary = ", ".join(f"{c.name} ({c.duration_s}s)" for c in check_results)
            rev = run_agent(
                cfg.runners[review_tier.runner],
                review_tier.model,
                _review_prompt(
                    task,
                    diff_text(wt, cfg.focus_branch),
                    review_rounds,
                    prior_findings=prior_findings,
                    checks_summary=checks_summary,
                ),
                wt,
                readonly=True,
            )
            _record_cost(st, rev)
            passed = rev.ok and _review_passed(rev.stdout)
            categories, findings = ([], []) if passed else _extract_review_reasons(rev.stdout or rev.stderr)
            review_history.append({"round": review_rounds, "passed": passed, "findings": findings})
            log_event(
                cfg.state_path,
                "review.end",
                task=task.id,
                round=review_rounds,
                passed=passed,
                categories=categories,
                findings=findings,
                duration_s=rev.duration_s,
                runner=rev.runner,
                model=rev.model,
                cost_usd=rev.cost_usd,
            )
            if not passed:
                if review_rounds >= cfg.review_max_rounds:
                    summary = "; ".join(findings[:2]) or "review did not pass"
                    note = f"Review failed {review_rounds} rounds (human review required): {summary[:260]}"
                    st.status = "needs-human"
                    st.note = note
                    _write_pr_summary(cfg, task, st, files, check_results, review_history)
                    return _pause_for_human(cfg, st, note)
                prior_findings = findings
                feedback = f"Review round {review_rounds} findings:\n{(rev.stdout or rev.stderr)[-3000:]}"
                st.status = "running"
                save_state(cfg.state_path, st)
                continue

        # 3-tier human gate (protected > visual/feel > auto-merge) & PR summary
        gate_reason, protected_hits, visual_hits, gate_note = _evaluate_human_gate(
            cfg,
            task,
            files,
            approved_protected=approved_protected,
            pr_url=st.pr_url if cfg.pr_enabled else "",
        )
        if cfg.pr_enabled:
            if gate_reason:
                st.protected_paths = protected_hits if gate_reason == "protected" else []
                st.visual_gate_paths = visual_hits if gate_reason == "visual" else []
                pause_reason = gate_reason
                pause_note = gate_note
            elif not cfg.pr_auto_merge:
                pause_reason = "manual"
                pause_note = (
                    f"PR ready for human merge ({st.pr_url}). "
                    f"Approve on Mission Control or `harness task approve {task.id}`."
                )
            else:
                pause_reason = ""
                pause_note = ""

            if pause_note:
                st.status = "needs-human"
                st.gate_reason = pause_reason
                st.note = pause_note
            summary_path = _write_pr_summary(
                cfg, task, st, files, check_results, review_history, protected_hits=protected_hits
            )
            upd = update_pr(cfg, st.pr_url, pr_title, summary_path)
            if not upd.ok:
                return _pause_for_human(cfg, st, f"PR update failed: {upd.error[:300]}")
            log_event(
                cfg.state_path,
                "pr.updated",
                task=task.id,
                url=st.pr_url,
                number=st.pr_number,
                stage="post-review",
            )
            if cfg.pr_draft:
                rdy = mark_pr_ready(cfg, st.pr_url)
                if not rdy.ok:
                    return _pause_for_human(cfg, st, f"PR ready failed: {rdy.error[:300]}")
                log_event(cfg.state_path, "pr.ready", task=task.id, url=st.pr_url, number=st.pr_number)

            if pause_note:
                return _pause_for_human(cfg, st, pause_note, reason=pause_reason)

            mrg = merge_pr(cfg, st.pr_url)
            if not mrg.ok:
                return _pause_for_human(cfg, st, f"PR merge failed ({st.pr_url}): {mrg.error[:300]}")
            st.status = "done"
            st.gate_reason = ""
            st.protected_paths = []
            st.visual_gate_paths = []
            label = f"PR #{st.pr_number} ({st.pr_url})" if st.pr_number else st.pr_url
            st.note = f"Merged {label} onto {cfg.focus_branch}"
            save_state(cfg.state_path, st)
            _write_pr_summary(cfg, task, st, files, check_results, review_history, protected_hits=[])
            log_event(
                cfg.state_path,
                "pr.merged",
                task=task.id,
                url=st.pr_url,
                number=st.pr_number,
                method=cfg.pr_merge_method,
            )
            log_event(cfg.state_path, "task.done", task=task.id, pr_url=st.pr_url, pr_number=st.pr_number)
            remove_worktree(cfg.root, wt)
            return st

        if gate_reason:
            st.protected_paths = protected_hits if gate_reason == "protected" else []
            st.visual_gate_paths = visual_hits if gate_reason == "visual" else []
            st.status = "needs-human"
            st.gate_reason = gate_reason
            st.note = gate_note
            _write_pr_summary(cfg, task, st, files, check_results, review_history, protected_hits=protected_hits)
            return _pause_for_human(cfg, st, gate_note, reason=gate_reason)

        _write_pr_summary(cfg, task, st, files, check_results, review_history, protected_hits=protected_hits)

        # Serialized rebase -> verify merged result -> fast-forward
        final_checks = check_results
        try:
            with merge_lock(cfg.state_path / "merge.lock"):
                if not is_clean(cfg.root, ignore_untracked=True):
                    return _pause_for_human(
                        cfg,
                        st,
                        f"Primary repo {cfg.root} has uncommitted tracked changes; commit or stash first.",
                    )
                rebased_ok, moved, rebased_info = rebase_onto(wt, cfg.focus_branch)
                if not rebased_ok:
                    return _pause_for_human(cfg, st, rebased_info)

                if moved:
                    post_ok, post_results = run_project_checks(
                        cfg, wt, task.checks, artifacts_dir=cfg.artifacts_path / task.id
                    )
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
                        build_failures += 1
                        failed_names, detail = _format_check_failures(post_results)
                        feedback = (
                            f"Post-rebase check(s) `{failed_names}` failed on {rebased_info[:8]} "
                            f"(after rebasing onto `{cfg.focus_branch}`):\n{detail}"
                        )
                        if build_failures >= cfg.build_max_attempts:
                            return _pause_for_human(
                                cfg,
                                st,
                                f"Post-rebase check `{failed_names}` failed on {rebased_info[:8]}: {detail[:260]}",
                            )
                        st.status = "running"
                        save_state(cfg.state_path, st)
                        continue
                    final_checks = post_results

                merged = fast_forward(cfg.root, wt, branch, cfg.focus_branch)
        except GitError as exc:
            return _pause_for_human(cfg, st, str(exc))

        if not merged.ok:
            return _pause_for_human(cfg, st, merged.error)

        st.status = "done"
        st.landed_commit = merged.commit
        st.gate_reason = ""
        st.protected_paths = []
        st.visual_gate_paths = []
        st.note = f"Merged {merged.commit[:8]} onto {cfg.focus_branch}"
        save_state(cfg.state_path, st)
        _write_pr_summary(cfg, task, st, files, final_checks, review_history, protected_hits=[])
        log_event(cfg.state_path, "task.done", task=task.id, commit=merged.commit)
        remove_worktree(cfg.root, wt)
        return st

    return _pause_for_human(cfg, st, "Exceeded maximum build/review iterations.")


def land_task(
    cfg: HarnessConfig,
    task: Task,
    *,
    approved_protected: bool = False,
) -> TaskState:
    """Run checks -> independent review -> 3-tier gate -> auto-merge on an existing task worktree."""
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
    st.note = ""
    save_state(cfg.state_path, st)
    log_event(cfg.state_path, "task.land.start", task=task.id, branch=branch)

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
        failed_names, detail = _format_check_failures(check_results)
        return _pause_for_human(cfg, st, f"Checks red (`{failed_names}`): {detail[:300]}", reason="escalation")

    review_history: list[dict] = []
    review_tier = cfg.tiers.get("review")
    if review_tier:
        st.status = "review"
        st.review_rounds += 1
        st.reviewed_by = f"{review_tier.runner}:{review_tier.model}"
        save_state(cfg.state_path, st)
        checks_summary = ", ".join(f"{c.name} ({c.duration_s}s)" for c in check_results)
        rev = run_agent(
            cfg.runners[review_tier.runner],
            review_tier.model,
            _review_prompt(task, diff_text(wt, cfg.focus_branch), st.review_rounds, checks_summary=checks_summary),
            wt,
            readonly=True,
        )
        _record_cost(st, rev)
        passed = rev.ok and _review_passed(rev.stdout)
        categories, findings = ([], []) if passed else _extract_review_reasons(rev.stdout or rev.stderr)
        review_history.append({"round": st.review_rounds, "passed": passed, "findings": findings})
        log_event(
            cfg.state_path,
            "review.end",
            task=task.id,
            round=st.review_rounds,
            passed=passed,
            categories=categories,
            findings=findings,
            duration_s=rev.duration_s,
            runner=rev.runner,
            model=rev.model,
            cost_usd=rev.cost_usd,
        )
        if not passed:
            summary = "; ".join(findings[:2]) or "review did not pass"
            note = f"Review requested fixes: {summary[:260]}"
            st.status = "needs-human"
            st.gate_reason = "escalation"
            st.note = note
            _write_pr_summary(cfg, task, st, files, check_results, review_history)
            return _pause_for_human(cfg, st, note, reason="escalation")

    gate_reason, protected_hits, visual_hits, gate_note = _evaluate_human_gate(
        cfg, task, files, approved_protected=approved_protected
    )
    if gate_reason:
        st.protected_paths = protected_hits if gate_reason == "protected" else []
        st.visual_gate_paths = visual_hits if gate_reason == "visual" else []
        st.status = "needs-human"
        st.gate_reason = gate_reason
        st.note = gate_note
        _write_pr_summary(cfg, task, st, files, check_results, review_history, protected_hits=protected_hits)
        return _pause_for_human(cfg, st, gate_note, reason=gate_reason)

    final_checks = check_results
    try:
        with merge_lock(cfg.state_path / "merge.lock"):
            if not is_clean(cfg.root, ignore_untracked=True):
                return _pause_for_human(
                    cfg,
                    st,
                    f"Primary repo {cfg.root} has uncommitted tracked changes; commit or stash first.",
                )
            rebased_ok, moved, rebased_info = rebase_onto(wt, cfg.focus_branch)
            if not rebased_ok:
                return _pause_for_human(cfg, st, rebased_info)
            if moved:
                post_ok, post_results = run_project_checks(
                    cfg, wt, task.checks, artifacts_dir=cfg.artifacts_path / task.id
                )
                log_event(
                    cfg.state_path,
                    "checks.post_rebase",
                    task=task.id,
                    attempt=st.attempts or 1,
                    sha=rebased_info,
                    ok=post_ok,
                    steps=[{"name": c.name, "ok": c.ok, "duration_s": c.duration_s} for c in post_results],
                )
                if not post_ok:
                    failed_names, detail = _format_check_failures(post_results)
                    return _pause_for_human(
                        cfg,
                        st,
                        f"Post-rebase check `{failed_names}` failed on {rebased_info[:8]}: {detail[:260]}",
                    )
                final_checks = post_results
            merged = fast_forward(cfg.root, wt, branch, cfg.focus_branch)
    except GitError as exc:
        return _pause_for_human(cfg, st, str(exc))

    if not merged.ok:
        return _pause_for_human(cfg, st, merged.error)

    st.status = "done"
    st.landed_commit = merged.commit
    st.gate_reason = ""
    st.protected_paths = []
    st.visual_gate_paths = []
    st.note = f"Merged {merged.commit[:8]} onto {cfg.focus_branch}"
    save_state(cfg.state_path, st)
    _write_pr_summary(cfg, task, st, files, final_checks, review_history, protected_hits=[])
    log_event(cfg.state_path, "task.done", task=task.id, commit=merged.commit)
    remove_worktree(cfg.root, wt)
    return st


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


def deps_met(cfg: HarnessConfig, task: Task) -> bool:
    for dep in task.depends_on:
        if load_state(cfg.state_path, dep).status != "done":
            return False
    return True


def tick_once(cfg: HarnessConfig) -> list[TaskState]:
    """Advance draft tickets (when auto-revise is on) and up to `concurrency` ready tasks."""
    if is_paused(cfg.state_path):
        log_event(cfg.state_path, "tick.paused")
        return []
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
    for task in list_tasks(cfg.tasks_path):
        if len(ran) >= cfg.concurrency:
            break
        st = load_state(cfg.state_path, task.id)
        if st.status == "ready" and deps_met(cfg, task):
            ran.append(run_task(cfg, task))
    log_event(cfg.state_path, "tick.end", ran=len(ran))
    return ran
