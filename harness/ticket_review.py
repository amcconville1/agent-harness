"""Pre-build ticket review, auto-revision, and review verdict parsing."""

from __future__ import annotations

from pathlib import Path
import re

from .config import HarnessConfig
from .git_ops import GitError, repo_snapshot
from .runners import RunResult, run_agent
from .tasks import (
    Task,
    TaskState,
    load_state,
    log_event,
    parse_task_file,
    save_run_log,
    save_state,
    task_digest,
    validate_task_template,
)


_REASON_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("missing-test", ("test", "coverage", "assert", "regression")),
    ("safety", ("unwrap", "panic", "crash", "leak", "security", "unsafe", "injection")),
    ("bloat", ("bloat", "unused", "dead", "over-engineer", "duplicate", "redundant")),
    ("criteria", ("criteria", "requirement", "missing", "spec")),
    ("style", ("format", "lint", "naming", "doc", "comment", "clippy")),
    ("bug", ("bug", "wrong", "broken", "fail", "error", "edge case", "race")),
)


def has_verdict(output: str) -> bool:
    return bool(re.search(r"^\s*VERDICT:\s*(PASS|FIX|REVISE)\b", output, re.IGNORECASE | re.MULTILINE))


def review_passed(output: str) -> bool:
    if re.search(r"^\s*VERDICT:\s*(FIX|REVISE)\b", output, re.IGNORECASE | re.MULTILINE):
        return False
    return bool(re.search(r"^\s*VERDICT:\s*PASS\b", output, re.IGNORECASE | re.MULTILINE))


def extract_review_reasons(output: str) -> tuple[list[str], list[str]]:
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


def record_cost(st: TaskState, res: RunResult) -> None:
    if res.cost_usd is not None:
        st.cost_usd += res.cost_usd


def _safe_snapshot(repo: Path) -> tuple[str, str] | None:
    try:
        return repo_snapshot(repo)
    except GitError:
        return None


def _porcelain_paths(status_text: str) -> set[str]:
    paths: set[str] = set()
    for line in status_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            p = parts[1].strip().strip('"').replace("\\", "/")
            if " -> " in p:
                p = p.split(" -> ", 1)[1].strip('"')
            paths.add(p)
    return paths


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
        "5. **Safety & rules**: Does it respect protected paths, existing decisions, and the project ruleset?\n"
        + (
            "6. **Eval plan**: Is the `## Eval Plan` hypothesis falsifiable and matched to a real eval suite or rationale?\n\n"
            if cfg.eval_require_eval_plan
            else "\n"
        )
        + f"Configured automated checks: {checks}\n"
        f"Protected paths: {protected}\n"
        f"{rules_block}\n"
        "Only block on real specification flaws (not minor wording preferences). "
        "Output either `VERDICT: PASS` on its own line, or `VERDICT: REVISE` followed by concrete "
        "`[category] description` blockers where category is one of "
        "`already-exists`, `scope`, `done-when`, `testing`, `robustness`, `safety`, `eval`, `template`, `other`.\n\n"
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

    template_issues = validate_task_template(
        task,
        require_eval_plan=cfg.eval_require_eval_plan,
        valid_eval_suites=tuple(s.name for s in cfg.evals),
    )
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

    before = _safe_snapshot(cfg.root)
    prompt = _ticket_review_prompt(cfg, task, rules_text)
    rev = run_agent(
        cfg.runners[tier.runner],
        tier.model,
        prompt,
        cfg.root,
        readonly=True,
        timeout_s=cfg.agent_timeout_s,
        extra_env=cfg.loop_env,
    )
    after = _safe_snapshot(cfg.root)
    save_run_log(
        cfg.state_path,
        task.id,
        "ticket-review",
        1,
        runner=rev.runner,
        model=rev.model,
        exit_code=rev.exit_code,
        duration_s=rev.duration_s,
        cost_usd=rev.cost_usd,
        prompt=prompt,
        stdout=rev.stdout,
        stderr=rev.stderr,
    )
    record_cost(st, rev)
    out = (rev.stdout or rev.stderr or "").strip()

    if before is not None and after is not None and before != after:
        passed = False
        categories = ["safety"]
        findings = ["[safety] Read-only ticket reviewer modified the repository."]
    else:
        passed = rev.ok and review_passed(out)
        categories, findings = ([], []) if passed else extract_review_reasons(out)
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
        "`<details><summary>Agent Context</summary>` with `## Files to read`, `## Test plan`, `## Evidence`"
        " — and `## Eval Plan` if present).\n"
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

    rel_ticket = ""
    try:
        rel_ticket = current.path.resolve().relative_to(cfg.root.resolve()).as_posix()
    except ValueError:
        rel_ticket = current.path.name

    for revise_round in range(1, cfg.ticket_review_max_rounds + 1):
        before = _safe_snapshot(cfg.root)
        prompt = _ticket_revise_prompt(cfg, current, findings, revise_round)
        rev_res = run_agent(
            cfg.runners[reviser_tier.runner],
            reviser_tier.model,
            prompt,
            cfg.root,
            readonly=False,
            timeout_s=cfg.agent_timeout_s,
            extra_env=cfg.loop_env,
        )
        after = _safe_snapshot(cfg.root)
        save_run_log(
            cfg.state_path,
            current.id,
            "ticket-revise",
            revise_round,
            runner=rev_res.runner,
            model=rev_res.model,
            exit_code=rev_res.exit_code,
            duration_s=rev_res.duration_s,
            cost_usd=rev_res.cost_usd,
            prompt=prompt,
            stdout=rev_res.stdout,
            stderr=rev_res.stderr,
        )
        st = load_state(cfg.state_path, current.id)
        record_cost(st, rev_res)
        save_state(cfg.state_path, st)

        scope_err = ""
        if before is not None and after is not None:
            if before[0] != after[0]:
                scope_err = "Ticket reviser created a git commit."
            else:
                new_paths = _porcelain_paths(after[1]) - _porcelain_paths(before[1])
                disallowed = sorted(p for p in new_paths if p != rel_ticket)
                if disallowed:
                    scope_err = f"Ticket reviser modified files outside {rel_ticket}: {', '.join(disallowed)}"

        parse_err = ""
        updated = current
        if rev_res.ok and not scope_err:
            try:
                updated = parse_task_file(current.path)
            except ValueError as exc:
                parse_err = str(exc)

        unchanged_err = ""
        if rev_res.ok and not scope_err and not parse_err and task_digest(updated) == task_digest(current):
            unchanged_err = f"Ticket reviser made no changes to {rel_ticket}."
        else:
            current = updated

        err_msg = scope_err or parse_err or unchanged_err
        ev_extra = {"error": err_msg} if err_msg else {}
        log_event(
            cfg.state_path,
            "ticket_review.revise",
            task=current.id,
            round=revise_round,
            ok=rev_res.ok and not err_msg,
            duration_s=rev_res.duration_s,
            runner=rev_res.runner,
            model=rev_res.model,
            cost_usd=rev_res.cost_usd,
            **ev_extra,
        )
        if not rev_res.ok:
            findings = [f"[other] Ticket reviser exited {rev_res.exit_code}", *findings][:5]
            break
        if scope_err:
            findings = [f"[safety] {scope_err}"]
            break
        if parse_err:
            findings = [f"[template] Ticket reviser produced invalid frontmatter: {parse_err}"]
            break
        if unchanged_err:
            findings = [f"[other] {unchanged_err}", *findings][:5]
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
