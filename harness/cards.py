"""Plain-English decision cards and inbox rendering for human triage."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re

from .tasks import Task, TaskState, _markdown_sections, summary_file, ticket_review_current

_BULLET_RE = re.compile(r"^\s*[-*+]\s+")


def _strip_bullets(section: str, limit: int | None = None) -> list[str]:
    items = [ln for raw in section.splitlines() if (ln := _BULLET_RE.sub("", raw).strip())]
    return items[:limit] if limit is not None else items


def _ticket_review_status(task: Task, st: TaskState) -> str:
    return "PASS" if ticket_review_current(task, st) else {"pass": "stale", "revise": "REVISE"}.get(st.ticket_review, "unreviewed")


def _format_depends_on(deps: list[str], tasks: Mapping[str, Task], states: Mapping[str, TaskState]) -> str:
    if not deps:
        return "none"
    parts = []
    for dep_id in deps:
        dep_t, dep_st = tasks.get(dep_id), states.get(dep_id)
        label = f"{dep_t.title} [{dep_id}]" if dep_t else f"[{dep_id}]"
        parts.append(f"{label} ({dep_st.status})" if dep_st is not None else label)
    return ", ".join(parts)


def _verification_lines(st: TaskState, summary_text: str) -> list[str]:
    lines = _strip_bullets(_markdown_sections(summary_text).get("verification", "")) if summary_text else []
    if not lines and (st.review_rounds or st.reviewed_by):
        lines.append(f"Code review: {st.review_rounds} round(s)" + (f" by {st.reviewed_by}" if st.reviewed_by else ""))
    if (st.eval_suite or st.eval_verdict) and not any(ln.lower().startswith("eval") for ln in lines):
        detail = f" — {st.eval_summary}" if st.eval_summary else ""
        lines.append(f"Eval ({st.eval_suite or 'inline'}): {st.eval_verdict or 'unknown'}{detail}")
    return lines


def _approve_outcome(st: TaskState, focus_branch: str, pr_enabled: bool, pr_merge_method: str = "") -> str:
    reason = st.gate_reason or "manual"
    if reason in ("escalation", "infra"):
        return f"blocked without --force (gate: {reason}; fix or re-run first)"
    if pr_enabled and st.pr_url:
        pr_label = f"PR #{st.pr_number}" if st.pr_number else "PR"
        method = f" via {pr_merge_method}" if pr_merge_method else ""
        action = f"merge {pr_label}{method} onto {focus_branch}"
    else:
        action = f"rebase and fast-forward onto {focus_branch}"
    if reason == "checkout":
        action += " (once primary checkout is clean)"
    elif st.eval_verdict in ("regressed", "not-comparable"):
        action += f"; re-anchor {st.eval_suite or 'inline'} eval baseline"
    return action


def _next_command(task: Task, st: TaskState) -> str:
    if st.status == "draft":
        return f"harness task review {task.id}" if st.ticket_review == "revise" else f"harness task ready {task.id}"
    if st.status == "needs-human":
        if st.gate_reason in ("escalation", "infra"):
            return f'harness task request-changes {task.id} --feedback "..."  |  harness run {task.id}'
        return f'harness task approve {task.id}  |  harness task request-changes {task.id} --feedback "..."'
    if st.status == "done":
        return f"none (done; undo with: harness revert {task.id})" if st.landed_commit else "none (done)"
    return {
        "ready": f"harness run {task.id}",
        "running": "harness status (in progress)",
        "review": "harness status (in progress)",
        "parked": f"harness task ready {task.id}",
    }.get(st.status, "harness status")


def _card_links(task: Task, st: TaskState, summary_path: Path | None, full: bool) -> list[str]:
    has_sum = summary_path is not None and summary_path.is_file()
    lines: list[str] = []
    if (full or not (st.status == "needs-human" and has_sum)) and task.path is not None:
        lines.append(f"  Ticket: {task.path.resolve().as_uri()}")
    if has_sum and (full or st.status == "needs-human"):
        lines.append(f"  Summary file: {summary_path.resolve().as_uri()}")
    if st.pr_url:
        lines.append(f"  PR: {st.pr_url}")
    return lines


def _draft_lines(
    task: Task, st: TaskState, tasks: Mapping[str, Task], states: Mapping[str, TaskState], full: bool
) -> list[str]:
    review_state = _ticket_review_status(task, st)
    lines = [f"  Depends on: {_format_depends_on(task.depends_on, tasks, states)}"]
    if full:
        lines.append(f"  Checks ({len(task.checks)}):" if task.checks else "  Checks: 0")
        lines.extend([*(f"    - {c}" for c in task.checks), f"  Ticket review: {review_state}"])
    else:
        lines.append(f"  Checks: {len(task.checks)} | Ticket review: {review_state}")
    if st.ticket_findings and (full or st.ticket_review == "revise"):
        lines.extend(["  Ticket findings:", *(f"    - {f}" for f in st.ticket_findings)])
    return lines


def _gate_lines(
    st: TaskState, summary_text: str, focus_branch: str, pr_enabled: bool, pr_merge_method: str, diff_stat: str, full: bool
) -> list[str]:
    lines = [f"  Gate: {st.gate_reason or 'manual'}"] if st.status == "needs-human" else []
    if st.protected_paths:
        lines.append(f"  Protected paths: {', '.join(st.protected_paths)}")
    if st.visual_gate_paths:
        lines.append(f"  Visual paths: {', '.join(st.visual_gate_paths)}")
    if diff_stat:
        lines.append(f"  Diff: {diff_stat}")
    if verif := _verification_lines(st, summary_text):
        lines.extend(["  Verification:", *(f"    - {v}" for v in verif)])
    if full and st.landed_commit:
        lines.append(f"  Landed: {st.landed_commit[:8]}")
    if st.note and (full or st.gate_reason in ("escalation", "infra", "checkout")):
        lines.append(f"  Note: {st.note}")
    if full and st.human_feedback:
        lines.extend(["  Human feedback:", *(f"    - {fb}" for fb in st.human_feedback)])
    if st.status == "needs-human":
        lines.append(f"  Approve will: {_approve_outcome(st, focus_branch, pr_enabled, pr_merge_method)}")
    return lines


def render_decision_card(
    task: Task, st: TaskState, *, state_dir: Path | None = None, summary_path: Path | None = None,
    summary_text: str | None = None, tasks_by_id: Mapping[str, Task] | None = None,
    states_by_id: Mapping[str, TaskState] | None = None, focus_branch: str = "main",
    pr_enabled: bool = False, pr_merge_method: str = "", diff_stat: str = "", full: bool = False,
) -> str:
    """Render a compact (inbox) or full (`task show`) plain-English decision card."""
    resolved_sum = summary_path or (summary_file(state_dir, task.id) if state_dir is not None else None)
    if summary_text is None and resolved_sum is not None and resolved_sum.is_file():
        summary_text = resolved_sum.read_text(encoding="utf-8", errors="replace")
    sections = _markdown_sections(task.body)
    lines = [f"{task.title} [{task.id}] ({st.status})"]
    if full:
        lines.append(f"  Brief: {(task.brief or '').strip() or 'General'}")
    lines.extend(_card_links(task, st, resolved_sum, full))
    if sum_lines := _strip_bullets(sections.get("summary", ""), limit=None if full else 2):
        lines.extend([f"  Summary: {sum_lines[0]}", *(f"           {ln}" for ln in sum_lines[1:])])
    if full and (done := [ln.strip() for ln in sections.get("done when", "").splitlines() if ln.strip()]):
        lines.extend(["  Done when:", *(f"    {item}" for item in done)])
    if st.status == "draft" or full:
        lines.extend(_draft_lines(task, st, tasks_by_id or {}, states_by_id or {}, full))
    if st.status == "needs-human" or full:
        lines.extend(_gate_lines(st, summary_text or "", focus_branch, pr_enabled, pr_merge_method, diff_stat, full))
    lines.append(f"  Next: {_next_command(task, st)}")
    return "\n".join(lines)


def render_inbox(
    tasks: list[Task], states_by_id: Mapping[str, TaskState], *, state_dir: Path | None = None,
    summary_texts: Mapping[str, str] | None = None, diff_stats: Mapping[str, str] | None = None,
    focus_branch: str = "main", pr_enabled: bool = False, pr_merge_method: str = "",
) -> str:
    """Render `harness inbox`: `needs-human` first, then `draft`, grouped by brief."""
    tasks_by_id = {t.id: t for t in tasks}
    pairs = [(t, states_by_id.get(t.id, TaskState(id=t.id))) for t in tasks]
    sections = [
        ("Needs Human — Merge & Gate Decisions", [(t, s) for t, s in pairs if s.status == "needs-human"]),
        ("Draft — Spec Approvals", [(t, s) for t, s in pairs if s.status == "draft"]),
    ]
    if not any(items for _, items in sections):
        return "Inbox empty — no tasks waiting on human decisions.\n"
    blocks: list[str] = []
    for heading, items in sections:
        if not items:
            continue
        groups: dict[str, list[tuple[Task, TaskState]]] = {}
        for task, st in items:
            groups.setdefault((task.brief or "").strip() or "General", []).append((task, st))
        ordered = [k for k in groups if k != "General"] + (["General"] if "General" in groups else [])
        sec = [f"== {heading} ({len(items)}) =="]
        for brief in ordered:
            sec.append(f"[{brief}]")
            for task, st in groups[brief]:
                sec.extend([
                    render_decision_card(
                        task, st, state_dir=state_dir, summary_text=(summary_texts or {}).get(task.id),
                        tasks_by_id=tasks_by_id, states_by_id=states_by_id, focus_branch=focus_branch,
                        pr_enabled=pr_enabled, pr_merge_method=pr_merge_method,
                        diff_stat=(diff_stats or {}).get(task.id, ""), full=False,
                    ),
                    "",
                ])
        blocks.append("\n".join(sec).rstrip())
    return "\n\n".join(blocks) + "\n"
