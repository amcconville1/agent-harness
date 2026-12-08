"""Plain Markdown tasks with TOML frontmatter and lightweight JSON runtime state."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import tomllib


VALID_STATUSES = ("draft", "ready", "running", "review", "needs-human", "done", "parked")
TASK_ID_RE = re.compile(r"^T-(\d+)$")


@dataclass
class Task:
    id: str
    title: str
    brief: str = ""
    depends_on: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    human_gate: str = ""
    eval: str = ""
    review: str = ""
    body: str = ""
    path: Path | None = None


@dataclass
class TaskState:
    id: str
    status: str = "draft"
    branch: str = ""
    attempts: int = 0
    review_rounds: int = 0
    executed_by: str = ""
    reviewed_by: str = ""
    landed_commit: str = ""
    note: str = ""
    gate_reason: str = ""
    protected_paths: list[str] = field(default_factory=list)
    visual_gate_paths: list[str] = field(default_factory=list)
    human_feedback: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    ticket_review: str = ""
    ticket_digest: str = ""
    ticket_findings: list[str] = field(default_factory=list)
    pr_url: str = ""
    pr_number: str = ""
    eval_suite: str = ""
    eval_verdict: str = ""
    eval_summary: str = ""
    eval_depth: int = 0
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "branch": self.branch,
            "attempts": self.attempts,
            "review_rounds": self.review_rounds,
            "executed_by": self.executed_by,
            "reviewed_by": self.reviewed_by,
            "landed_commit": self.landed_commit,
            "note": self.note,
            "gate_reason": self.gate_reason,
            "protected_paths": list(self.protected_paths),
            "visual_gate_paths": list(self.visual_gate_paths),
            "human_feedback": list(self.human_feedback),
            "cost_usd": round(self.cost_usd, 4),
            "ticket_review": self.ticket_review,
            "ticket_digest": self.ticket_digest,
            "ticket_findings": list(self.ticket_findings),
            "pr_url": self.pr_url,
            "pr_number": self.pr_number,
            "eval_suite": self.eval_suite,
            "eval_verdict": self.eval_verdict,
            "eval_summary": self.eval_summary,
            "eval_depth": self.eval_depth,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> TaskState:
        return cls(
            id=str(data["id"]),
            status=str(data.get("status", "draft")),
            branch=str(data.get("branch", "")),
            attempts=int(data.get("attempts", 0)),
            review_rounds=int(data.get("review_rounds", 0)),
            executed_by=str(data.get("executed_by", "")),
            reviewed_by=str(data.get("reviewed_by", "")),
            landed_commit=str(data.get("landed_commit", "")),
            note=str(data.get("note", "")),
            gate_reason=str(data.get("gate_reason", "")),
            protected_paths=list(data.get("protected_paths", [])),
            visual_gate_paths=list(data.get("visual_gate_paths", [])),
            human_feedback=list(data.get("human_feedback", [])),
            cost_usd=float(data.get("cost_usd", 0.0)),
            ticket_review=str(data.get("ticket_review", "")),
            ticket_digest=str(data.get("ticket_digest", "")),
            ticket_findings=list(data.get("ticket_findings", [])),
            pr_url=str(data.get("pr_url", "")),
            pr_number=str(data.get("pr_number", "")),
            eval_suite=str(data.get("eval_suite", "")),
            eval_verdict=str(data.get("eval_verdict", "")),
            eval_summary=str(data.get("eval_summary", "")),
            eval_depth=int(data.get("eval_depth", 0)),
            updated_at=str(data.get("updated_at", "")),
        )


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_task_file(path: Path) -> Task:
    text = path.read_text(encoding="utf-8-sig")
    if not text.startswith("+++\n"):
        raise ValueError(f"{path}: expected TOML frontmatter starting with +++")
    end = text.find("\n+++\n", 4)
    if end == -1:
        raise ValueError(f"{path}: unclosed +++ TOML frontmatter")
    meta = tomllib.loads(text[4:end])
    body = text[end + 5 :].strip()
    tid = str(meta.get("id") or path.stem)
    title = str(meta.get("title") or tid)
    raw_gate = meta.get("human_gate", "")
    if isinstance(raw_gate, bool):
        human_gate = "visual" if raw_gate else ""
    else:
        human_gate = str(raw_gate or "").strip().lower()
    raw_review = meta.get("review", "")
    if not isinstance(raw_review, str):
        raise ValueError(f"{path}: review must be '', 'skip', or 'require'")
    review = raw_review.strip().lower()
    if review not in ("", "skip", "require"):
        raise ValueError(f"{path}: invalid review={review!r} (expected '', 'skip', or 'require')")
    return Task(
        id=tid,
        title=title,
        brief=str(meta.get("brief", "")),
        depends_on=[str(d) for d in meta.get("depends_on", [])],
        checks=[str(c) for c in meta.get("checks", [])],
        human_gate=human_gate,
        eval=str(meta.get("eval", "")).strip(),
        review=review,
        body=body,
        path=path,
    )


def list_tasks(tasks_dir: Path) -> list[Task]:
    if not tasks_dir.is_dir():
        return []
    items = []
    for p in sorted(tasks_dir.glob("T-*.md"), key=lambda x: _sort_key(x.stem)):
        try:
            items.append(parse_task_file(p))
        except (ValueError, tomllib.TOMLDecodeError) as exc:
            print(f"warning: skipping malformed task {p.name}: {exc}", file=sys.stderr)
    return items


def _sort_key(tid: str) -> tuple[int, str]:
    m = TASK_ID_RE.match(tid)
    return (int(m.group(1)), tid) if m else (10**9, tid)


def next_task_id(tasks_dir: Path) -> str:
    highest = 0
    if tasks_dir.is_dir():
        for p in tasks_dir.glob("T-*.md"):
            m = TASK_ID_RE.match(p.stem)
            if m:
                highest = max(highest, int(m.group(1)))
    return f"T-{highest + 1:03d}"


DEFAULT_TASK_BODY = """## Summary
- One-sentence summary of the outcome for a human reader.

## Source
- Why this task exists (user note, issue link, or failing check).

## Done when
- [ ] Observable outcome verified by a test or deterministic check.

## Out of scope
- Keep edits strictly scoped to this task; do not refactor unrelated files.

<details><summary>Agent Context</summary>

## Files to read
- List key starting files or docs here.

## Test plan
- List targeted tests or commands that prove the change works.

## Evidence
- Optional: drop visual proof (.webp/.png/.mp4) into `$HARNESS_ARTIFACTS_DIR` via a task check.

</details>
"""

_REQUIRED_SECTIONS = ("Source", "Done when", "Out of scope", "Files to read")
_PLACEHOLDER_LINES = (
    "One-sentence summary of the outcome for a human reader.",
    "Why this task exists (user note, issue link, or failing check).",
    "Observable outcome verified by a test or deterministic check.",
    "List key starting files or docs here.",
    "List targeted tests or commands that prove the change works.",
)
_EVAL_PLAN_PLACEHOLDERS = (
    "Expected measurable outcome (quality, cost, latency, turns, or zero-regression).",
    "Configured eval suite (or `none` with rationale) and pass/regression criteria.",
)
_DETAILS_WRAPPER_RE = re.compile(
    r"</?details\b[^>]*>|<summary\b[^>]*>.*?</summary>",
    re.IGNORECASE,
)


def task_digest(task: Task) -> str:
    """Stable short hash of a task's specification so edits invalidate prior ticket reviews."""
    data: dict[str, object] = {
        "title": task.title,
        "brief": task.brief,
        "depends_on": task.depends_on,
        "checks": task.checks,
        "human_gate": task.human_gate,
        "body": task.body.strip(),
    }
    if task.eval:
        data["eval"] = task.eval
    if task.review:
        data["review"] = task.review
    payload = json.dumps(data, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def ticket_review_current(task: Task, st: TaskState) -> bool:
    return st.ticket_review == "pass" and st.ticket_digest == task_digest(task)


def _markdown_sections(body: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current = ""
    for raw in body.splitlines():
        line = _DETAILS_WRAPPER_RE.sub("", raw)
        m = re.match(r"^##\s+(.+?)\s*$", line.strip())
        if m:
            current = m.group(1).strip().lower()
            sections.setdefault(current, [])
        elif current:
            if line.strip() or (not raw.strip() and sections[current]):
                sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


def extract_eval_hypothesis(body: str) -> str:
    """Extract the Hypothesis line from an optional `## Eval Plan` section."""
    sec = _markdown_sections(body).get("eval plan", "")
    if not sec:
        return ""
    for line in sec.splitlines():
        m = re.match(r"^\s*[-*]?\s*(?:\*\*)?hypothesis(?:\*\*)?\s*:\s*(.+)$", line, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return sec.splitlines()[0].lstrip("-* ").strip()


def validate_task_template(
    task: Task,
    *,
    require_eval_plan: bool = False,
    valid_eval_suites: tuple[str, ...] = (),
) -> list[str]:
    """Fast deterministic template check run before spending LLM tokens on ticket review."""
    issues: list[str] = []
    if not task.title.strip() or task.title.strip() == task.id:
        issues.append("[template] Task title is missing or blank.")
    sections = _markdown_sections(task.body)
    for name in _REQUIRED_SECTIONS:
        content = sections.get(name.lower(), "")
        if not content:
            issues.append(f"[template] Missing or empty `## {name}` section.")
    for ph in _PLACEHOLDER_LINES:
        if ph in task.body:
            issues.append(f"[template] Untouched template placeholder: {ph}")
    done_text = sections.get("done when", "")
    if done_text and not re.search(r"^\s*[-*]\s+(\[[ xX]\]\s+)?\S", done_text, re.MULTILINE):
        issues.append("[done-when] `## Done when` needs at least one concrete checklist item.")
    if task.eval and task.eval != "none" and valid_eval_suites and task.eval not in valid_eval_suites:
        issues.append(f"[eval] Unknown eval suite {task.eval!r} (configured: {', '.join(valid_eval_suites)}).")
    if require_eval_plan:
        eval_text = sections.get("eval plan", "")
        if not eval_text:
            issues.append("[eval] Missing or empty `## Eval Plan` section (required by [eval].require_eval_plan).")
        for ph in _EVAL_PLAN_PLACEHOLDERS:
            if ph in task.body:
                issues.append(f"[eval] Untouched Eval Plan placeholder: {ph}")
    return issues


def create_task(
    tasks_dir: Path,
    title: str,
    *,
    brief: str = "",
    body: str = "",
    depends_on: list[str] | None = None,
    checks: list[str] | None = None,
    human_gate: str = "",
    eval_suite: str = "",
    review: str = "",
) -> Task:
    review_val = review.strip().lower()
    if review_val not in ("", "skip", "require"):
        raise ValueError(f"invalid review={review_val!r} (expected '', 'skip', or 'require')")
    tasks_dir.mkdir(parents=True, exist_ok=True)
    tid = next_task_id(tasks_dir)
    path = tasks_dir / f"{tid}.md"
    deps = json.dumps(depends_on or [])
    chks = json.dumps(checks or [])
    brief_line = f'brief = {json.dumps(brief)}\n' if brief else ""
    gate_line = f'human_gate = {json.dumps(human_gate.strip().lower())}\n' if human_gate.strip() else ""
    eval_line = f'eval = {json.dumps(eval_suite.strip())}\n' if eval_suite.strip() else ""
    review_line = f'review = {json.dumps(review_val)}\n' if review_val else ""
    content = (
        "+++\n"
        f'id = {json.dumps(tid)}\n'
        f'title = {json.dumps(title)}\n'
        f"{brief_line}"
        f"{gate_line}"
        f"{eval_line}"
        f"{review_line}"
        f"depends_on = {deps}\n"
        f"checks = {chks}\n"
        "+++\n\n"
        f"{body.strip() or DEFAULT_TASK_BODY.strip()}\n"
    )
    path.write_text(content, encoding="utf-8", newline="\n")
    return parse_task_file(path)


def state_file(state_dir: Path, tid: str) -> Path:
    return state_dir / "tasks" / f"{tid}.json"


def summary_file(state_dir: Path, tid: str) -> Path:
    return state_dir / "summaries" / f"{tid}.md"


def render_pr_summary(
    task: Task,
    st: TaskState,
    *,
    focus_branch: str = "main",
    changed_files: list[str] | None = None,
    checks: list[dict] | None = None,
    review_history: list[dict] | None = None,
    protected_hits: list[str] | None = None,
) -> str:
    """Render a two-part PR / change summary: human-readable top + collapsible Agent Context."""
    sections = _markdown_sections(task.body)
    top_summary = sections.get("summary") or f"- {task.title}"
    files = list(changed_files or [])
    check_rows = list(checks or [])
    reviews = list(review_history or [])
    prot = list(protected_hits if protected_hits is not None else st.protected_paths)

    verif_lines: list[str] = []
    if check_rows:
        passed_n = sum(1 for c in check_rows if c.get("ok"))
        items = ", ".join(
            f"`{c['name']}` {'PASS' if c.get('ok') else 'FAIL'} ({c.get('duration_s', 0)}s)"
            for c in check_rows
        )
        verif_lines.append(f"- Checks ({passed_n}/{len(check_rows)} passed): {items}")
    else:
        verif_lines.append("- Checks: none configured.")
    if reviews:
        last = reviews[-1]
        verdict = "PASS" if last.get("passed") else "FIX"
        by = f" by `{st.reviewed_by}`" if st.reviewed_by else ""
        verif_lines.append(f"- Code review: {verdict} after {len(reviews)} round(s){by}.")
    else:
        verif_lines.append("- Code review: not run.")
    if st.eval_suite or st.eval_verdict:
        ev_detail = f" — {st.eval_summary}" if st.eval_summary else ""
        verif_lines.append(f"- Eval (`{st.eval_suite or 'inline'}`): {st.eval_verdict or 'unknown'}{ev_detail}")

    notes: list[str] = []
    if prot:
        notes.append(
            f"- Touches protected paths: {', '.join(f'`{p}`' for p in prot)} "
            f"(approve via Mission Control or `harness task approve {task.id}`)."
        )
    if st.visual_gate_paths:
        notes.append(
            f"- Touches visual/feel paths: {', '.join(f'`{p}`' for p in st.visual_gate_paths)} "
            f"(review visual evidence on Mission Control or `harness task approve {task.id}`)."
        )
    if st.eval_verdict in ("regressed", "invalid-eval", "not-comparable"):
        ev_detail = f" ({st.eval_summary})" if st.eval_summary else ""
        notes.append(
            f"- Eval `{st.eval_suite or 'inline'}` {st.eval_verdict}{ev_detail} "
            f"(approve via Mission Control or `harness task approve {task.id}`)."
        )
    if st.landed_commit:
        notes.append(
            f"- Merged `{st.landed_commit[:8]}` onto `{focus_branch}`. "
            f"Revert with `harness revert {task.id}` or `git revert {st.landed_commit[:8]}`."
        )
    elif st.note:
        notes.append(f"- {st.note}")
    if not notes:
        notes.append("- No protected paths touched; ready for fast-forward merge.")

    file_lines = [f"- `{f}`" for f in files] or ["- (none)"]
    check_lines = [
        f"- `{c['name']}`: {'PASS' if c.get('ok') else 'FAIL'} ({c.get('duration_s', 0)}s)"
        for c in check_rows
    ] or ["- (none)"]
    review_lines: list[str] = []
    for r in reviews:
        verdict = "PASS" if r.get("passed") else "FIX"
        findings = r.get("findings") or []
        detail = f" — {'; '.join(findings)}" if findings else ""
        review_lines.append(f"- Round {r.get('round', '?')}: {verdict}{detail}")
    if not review_lines:
        review_lines = ["- (none)"]

    revert_cmd = (
        f"`harness revert {task.id}` / `git revert {st.landed_commit[:8]}`"
        if st.landed_commit
        else f"`harness revert {task.id}` (once merged)"
    )
    meta_lines = [
        f"- Task: `{task.id}`",
        f"- Status: `{st.status}`",
        f"- Branch: `{st.branch or '(none)'}` -> `{focus_branch}`",
        f"- Landed commit: `{st.landed_commit}`" if st.landed_commit else "- Landed commit: pending",
        *(
            [f"- PR: {st.pr_url}" + (f" (#{st.pr_number})" if st.pr_number else "")]
            if st.pr_url
            else []
        ),
        f"- Builder: `{st.executed_by or '(none)'}`",
        f"- Reviewer: `{st.reviewed_by or '(none)'}`",
        f"- Attempts: `{st.attempts}` | Review rounds: `{st.review_rounds}` | Cost: `${st.cost_usd:.4f}`",
        f"- Revert: {revert_cmd}",
    ]

    return (
        f"# {task.id}: {task.title}\n\n"
        f"## Summary\n{top_summary}\n\n"
        f"## Verification\n" + "\n".join(verif_lines) + "\n\n"
        f"## Human review notes\n" + "\n".join(notes) + "\n\n"
        "<details><summary>Agent Context</summary>\n\n"
        "## Changed files\n" + "\n".join(file_lines) + "\n\n"
        "## Checks run\n" + "\n".join(check_lines) + "\n\n"
        "## Review history\n" + "\n".join(review_lines) + "\n\n"
        "## Metadata\n" + "\n".join(meta_lines) + "\n\n"
        "</details>\n"
    )


def _atomic_write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(p)


def save_pr_summary(state_dir: Path, tid: str, content: str) -> Path:
    p = summary_file(state_dir, tid)
    _atomic_write(p, content.rstrip() + "\n")
    return p


def load_state(state_dir: Path, tid: str) -> TaskState:
    p = state_file(state_dir, tid)
    if not p.is_file():
        return TaskState(id=tid)
    return TaskState.from_dict(json.loads(p.read_text(encoding="utf-8")))


def save_state(state_dir: Path, st: TaskState) -> None:
    st.updated_at = now_iso()
    _atomic_write(state_file(state_dir, st.id), json.dumps(st.to_dict(), indent=2) + "\n")


def is_paused(state_dir: Path) -> bool:
    return (state_dir / "paused").is_file()


def set_paused(state_dir: Path, paused: bool) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    flag = state_dir / "paused"
    if paused:
        flag.write_text(now_iso() + "\n", encoding="utf-8", newline="\n")
    elif flag.exists():
        flag.unlink()


def save_run_log(
    state_dir: Path,
    tid: str,
    step: str,
    seq: int,
    *,
    runner: str,
    model: str,
    exit_code: int,
    duration_s: float,
    cost_usd: float | None,
    prompt: str,
    stdout: str,
    stderr: str,
) -> Path:
    """Persist one agent call's prompt and output under `<state_dir>/runs/<tid>/<step>-<seq>.log`."""
    p = state_dir / "runs" / tid / f"{step}-{seq:02d}.log"
    cost_str = f"${cost_usd:.4f}" if cost_usd is not None else "unknown"
    body = (
        f"at: {now_iso()}\n"
        f"task: {tid} | step: {step} #{seq} | runner: {runner}:{model}\n"
        f"exit_code: {exit_code} | duration_s: {duration_s} | cost: {cost_str}\n\n"
        f"=== PROMPT ===\n{prompt.rstrip()}\n\n"
        f"=== STDOUT ===\n{stdout.rstrip()}\n\n"
        f"=== STDERR ===\n{stderr.rstrip()}\n"
    )
    _atomic_write(p, body)
    return p


def log_event(state_dir: Path, kind: str, **fields: object) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    row = {"at": now_iso(), "kind": kind, **fields}
    with (state_dir / "events.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row) + "\n")


def latest_task_verification(events_path: Path, task_id: str) -> tuple[list[dict], list[dict]]:
    """Rebuild (check steps, review history) for a task's latest run or land from events.jsonl."""
    passed: list[dict] | None = None
    last_end: list[dict] = []
    reviews: list[dict] = []
    if not events_path.is_file():
        return [], []
    for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict) or ev.get("task") != task_id:
            continue
        kind = ev.get("kind")
        if kind in ("task.start", "task.land.start"):
            passed, last_end, reviews = None, [], []
        elif kind in ("checks.end", "checks.post_rebase") and ev.get("ok") is True:
            passed = ev.get("steps") or []
        elif kind == "checks.end":
            last_end = ev.get("steps") or []
        elif kind == "review.end":
            reviews.append({k: ev.get(k) for k in ("round", "passed", "findings")})
    return (last_end if passed is None else passed), reviews
