"""Plain Markdown tasks with TOML frontmatter and lightweight JSON runtime state."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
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
    protected_paths: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    ticket_review: str = ""
    ticket_digest: str = ""
    ticket_findings: list[str] = field(default_factory=list)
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
            "protected_paths": list(self.protected_paths),
            "cost_usd": round(self.cost_usd, 4),
            "ticket_review": self.ticket_review,
            "ticket_digest": self.ticket_digest,
            "ticket_findings": list(self.ticket_findings),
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
            protected_paths=list(data.get("protected_paths", [])),
            cost_usd=float(data.get("cost_usd", 0.0)),
            ticket_review=str(data.get("ticket_review", "")),
            ticket_digest=str(data.get("ticket_digest", "")),
            ticket_findings=list(data.get("ticket_findings", [])),
            updated_at=str(data.get("updated_at", "")),
        )


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_task_file(path: Path) -> Task:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("+++\n"):
        raise ValueError(f"{path}: expected TOML frontmatter starting with +++")
    end = text.find("\n+++\n", 4)
    if end == -1:
        raise ValueError(f"{path}: unclosed +++ TOML frontmatter")
    meta = tomllib.loads(text[4:end])
    body = text[end + 5 :].strip()
    tid = str(meta.get("id") or path.stem)
    title = str(meta.get("title") or tid)
    return Task(
        id=tid,
        title=title,
        brief=str(meta.get("brief", "")),
        depends_on=[str(d) for d in meta.get("depends_on", [])],
        checks=[str(c) for c in meta.get("checks", [])],
        body=body,
        path=path,
    )


def list_tasks(tasks_dir: Path) -> list[Task]:
    if not tasks_dir.is_dir():
        return []
    items = []
    for p in sorted(tasks_dir.glob("T-*.md"), key=lambda x: _sort_key(x.stem)):
        items.append(parse_task_file(p))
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


DEFAULT_TASK_BODY = """## Source
- Why this task exists (user note, issue link, or failing check).

## Done when
- [ ] Observable outcome verified by a test or deterministic check.

## Out of scope
- Keep edits strictly scoped to this task; do not refactor unrelated files.

## Files to read
- List key starting files or docs here.

## Evidence
- Optional: drop visual proof (.webp/.png/.mp4) into `$HARNESS_ARTIFACTS_DIR` via a task check.
"""

_REQUIRED_SECTIONS = ("Source", "Done when", "Out of scope", "Files to read")
_PLACEHOLDER_LINES = (
    "Why this task exists (user note, issue link, or failing check).",
    "Observable outcome verified by a test or deterministic check.",
    "List key starting files or docs here.",
)


def task_digest(task: Task) -> str:
    """Stable short hash of a task's specification so edits invalidate prior ticket reviews."""
    payload = json.dumps(
        {
            "title": task.title,
            "brief": task.brief,
            "depends_on": task.depends_on,
            "checks": task.checks,
            "body": task.body.strip(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def ticket_review_current(task: Task, st: TaskState) -> bool:
    return st.ticket_review == "pass" and st.ticket_digest == task_digest(task)


def _markdown_sections(body: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current = ""
    for line in body.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            current = m.group(1).strip().lower()
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


def validate_task_template(task: Task) -> list[str]:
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
    return issues


def create_task(
    tasks_dir: Path,
    title: str,
    *,
    brief: str = "",
    body: str = "",
    depends_on: list[str] | None = None,
    checks: list[str] | None = None,
) -> Task:
    tasks_dir.mkdir(parents=True, exist_ok=True)
    tid = next_task_id(tasks_dir)
    path = tasks_dir / f"{tid}.md"
    deps = json.dumps(depends_on or [])
    chks = json.dumps(checks or [])
    brief_line = f'brief = {json.dumps(brief)}\n' if brief else ""
    content = (
        "+++\n"
        f'id = {json.dumps(tid)}\n'
        f'title = {json.dumps(title)}\n'
        f"{brief_line}"
        f"depends_on = {deps}\n"
        f"checks = {chks}\n"
        "+++\n\n"
        f"{body.strip() or DEFAULT_TASK_BODY.strip()}\n"
    )
    path.write_text(content, encoding="utf-8", newline="\n")
    return parse_task_file(path)


def state_file(state_dir: Path, tid: str) -> Path:
    return state_dir / "tasks" / f"{tid}.json"


def load_state(state_dir: Path, tid: str) -> TaskState:
    p = state_file(state_dir, tid)
    if not p.is_file():
        return TaskState(id=tid)
    return TaskState.from_dict(json.loads(p.read_text(encoding="utf-8")))


def save_state(state_dir: Path, st: TaskState) -> None:
    st.updated_at = now_iso()
    p = state_file(state_dir, st.id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st.to_dict(), indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(p)


def is_paused(state_dir: Path) -> bool:
    return (state_dir / "paused").is_file()


def set_paused(state_dir: Path, paused: bool) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    flag = state_dir / "paused"
    if paused:
        flag.write_text(now_iso() + "\n", encoding="utf-8", newline="\n")
    elif flag.exists():
        flag.unlink()


def log_event(state_dir: Path, kind: str, **fields: object) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    row = {"at": now_iso(), "kind": kind, **fields}
    with (state_dir / "events.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row) + "\n")
