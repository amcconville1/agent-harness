"""Append-only improvement ledger with read-time folding and human quarantine."""

from __future__ import annotations

import json
from pathlib import Path

from .config import HarnessConfig
from .git_ops import file_lock
from .tasks import Task, create_task, load_state, now_iso, save_state


def read_records(ledger_path: Path) -> list[dict]:
    """Read all valid JSONL records from the append-only ledger."""
    if not ledger_path.is_file():
        return []
    out: list[dict] = []
    for line in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
            if isinstance(row, dict):
                out.append(row)
        except json.JSONDecodeError:
            continue
    return out


def _append_raw(ledger_path: Path, row: dict) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def fold_ledger(records: list[dict]) -> dict:
    """Fold append-only ledger records into entries, problems, proposals, and pending reflections."""
    entries: dict[str, dict] = {}
    order: list[str] = []
    dedup_keys: set[str] = set()
    proposals: dict[str, dict] = {}
    prop_order: list[str] = []

    for rec in records:
        kind = rec.get("kind")
        if kind == "entry":
            eid = str(rec.get("id", ""))
            if not eid:
                continue
            item = dict(rec)
            item["invalidated"] = False
            item["invalidation_reason"] = ""
            item["reflection"] = None
            entries[eid] = item
            order.append(eid)
            dk = str(rec.get("dedup_key", ""))
            if dk:
                dedup_keys.add(dk)
        elif kind == "invalidation":
            tid = str(rec.get("target_id", ""))
            if tid in entries:
                entries[tid]["invalidated"] = True
                entries[tid]["invalidation_reason"] = str(rec.get("reason", ""))
        elif kind == "reflection":
            tid = str(rec.get("target_id", ""))
            if tid in entries:
                entries[tid]["reflection"] = dict(rec)
        elif kind == "proposal":
            pid = str(rec.get("id", ""))
            if pid:
                p = dict(rec)
                p.setdefault("status", "proposed")
                p.setdefault("promoted_task_id", "")
                p.setdefault("dismiss_reason", "")
                proposals[pid] = p
                prop_order.append(pid)
        elif kind == "proposal_status":
            pid = str(rec.get("proposal_id", ""))
            if pid in proposals:
                proposals[pid]["status"] = str(rec.get("status", proposals[pid]["status"]))
                if rec.get("task_id"):
                    proposals[pid]["promoted_task_id"] = str(rec["task_id"])
                if rec.get("reason"):
                    proposals[pid]["dismiss_reason"] = str(rec["reason"])

    problems: dict[str, dict] = {}
    pending_reflection: list[dict] = []
    ordered_entries = [entries[eid] for eid in order]

    for ent in ordered_entries:
        if ent["invalidated"]:
            continue
        refl = ent.get("reflection")
        if ent.get("needs_reflection") and refl is None:
            pending_reflection.append(ent)
        if isinstance(refl, dict):
            pkey = str(refl.get("problem_key", "")).strip()
            if pkey:
                grp = problems.setdefault(
                    pkey,
                    {"problem_key": pkey, "title": "", "task_ids": set(), "entry_ids": [], "latest_at": ""},
                )
                if refl.get("title"):
                    grp["title"] = str(refl["title"])
                task_id = str(ent.get("task_id", "")) or ent["id"]
                grp["task_ids"].add(task_id)
                grp["entry_ids"].append(ent["id"])
                grp["latest_at"] = str(refl.get("at") or ent.get("at") or grp["latest_at"])

    folded_problems = {
        k: {
            "problem_key": v["problem_key"],
            "title": v["title"],
            "hits": len(v["task_ids"]),
            "task_ids": sorted(v["task_ids"]),
            "entry_ids": v["entry_ids"],
            "latest_at": v["latest_at"],
        }
        for k, v in sorted(problems.items())
    }
    ordered_proposals = []
    for pid in prop_order:
        p = proposals[pid]
        pkey = str(p.get("problem_key", ""))
        p["hits"] = folded_problems.get(pkey, {}).get("hits", 1)
        ordered_proposals.append(p)
    return {
        "entries": ordered_entries,
        "entries_by_id": entries,
        "dedup_keys": dedup_keys,
        "problems": folded_problems,
        "pending_reflection": pending_reflection,
        "proposals": ordered_proposals,
        "proposals_by_id": proposals,
    }


def problem_index(folded: dict) -> list[tuple[str, str]]:
    """Return full (problem_key, title) index for Reflector key consistency (C6)."""
    return [(p["problem_key"], p["title"]) for p in folded["problems"].values()]


def append_entry(ledger_path: Path, entry: dict) -> str | None:
    """Atomically allocate an ID and append a deduped ledger entry under file_lock (C7)."""
    lock_path = ledger_path.with_suffix(".lock")
    with file_lock(lock_path):
        records = read_records(ledger_path)
        folded = fold_ledger(records)
        dk = str(entry.get("dedup_key", ""))
        if dk and dk in folded["dedup_keys"]:
            return None
        next_num = len(folded["entries"]) + 1
        eid = f"L-{next_num:04d}"
        row = {"kind": "entry", "id": eid, "at": now_iso(), **entry}
        _append_raw(ledger_path, row)
        return eid


def append_invalidation(ledger_path: Path, target_id: str, reason: str, *, by: str = "human") -> dict:
    """Append an invalidation record quarantining a ledger entry (reduces hits at read time)."""
    lock_path = ledger_path.with_suffix(".lock")
    with file_lock(lock_path):
        folded = fold_ledger(read_records(ledger_path))
        if target_id not in folded["entries_by_id"]:
            raise ValueError(f"Ledger entry {target_id!r} not found.")
        row = {"kind": "invalidation", "target_id": target_id, "at": now_iso(), "reason": reason.strip(), "by": by}
        _append_raw(ledger_path, row)
        return row


def append_reflection(ledger_path: Path, target_id: str, reflection: dict) -> dict:
    """Append a reflection record linked to an existing ledger entry."""
    lock_path = ledger_path.with_suffix(".lock")
    with file_lock(lock_path):
        folded = fold_ledger(read_records(ledger_path))
        if target_id not in folded["entries_by_id"]:
            raise ValueError(f"Ledger entry {target_id!r} not found.")
        row = {"kind": "reflection", "target_id": target_id, "at": now_iso(), **reflection}
        _append_raw(ledger_path, row)
        return row


def append_proposal(ledger_path: Path, proposal: dict) -> str:
    """Append a Director-gated proposal under file_lock (dedupes open proposals on same problem_key)."""
    lock_path = ledger_path.with_suffix(".lock")
    with file_lock(lock_path):
        folded = fold_ledger(read_records(ledger_path))
        pkey = str(proposal.get("problem_key", ""))
        for existing in folded["proposals"]:
            if existing.get("problem_key") == pkey and existing.get("status") == "proposed":
                return str(existing["id"])
        pid = f"P-{len(folded['proposals']) + 1:04d}"
        row = {"kind": "proposal", "id": pid, "at": now_iso(), "status": "proposed", **proposal}
        _append_raw(ledger_path, row)
        return pid


def set_proposal_status(ledger_path: Path, pid: str, status: str, *, task_id: str = "", reason: str = "") -> dict:
    """Append a per-proposal status transition (promoted | dismissed)."""
    lock_path = ledger_path.with_suffix(".lock")
    with file_lock(lock_path):
        folded = fold_ledger(read_records(ledger_path))
        if pid not in folded["proposals_by_id"]:
            raise ValueError(f"Proposal {pid!r} not found.")
        row = {"kind": "proposal_status", "proposal_id": pid, "status": status, "task_id": task_id, "reason": reason.strip(), "at": now_iso()}
        _append_raw(ledger_path, row)
        return row


def promote_proposal(cfg: HarnessConfig, pid: str, *, ready: bool = False) -> Task:
    """Materialize a proposal into tasks/T-NNN.md and record incremented eval_depth in TaskState (C12)."""
    lpath = cfg.resolved_ledger_path
    folded = fold_ledger(read_records(lpath))
    prop = folded["proposals_by_id"].get(pid)
    if prop is None:
        raise ValueError(f"Proposal {pid!r} not found.")
    if prop.get("status") != "proposed":
        raise ValueError(f"Proposal {pid!r} is already {prop.get('status')!r}.")

    done_items = prop.get("done_when") or ["Resolve the regression or friction noted in the ledger."]
    done_md = "\n".join(f"- [ ] {item}" for item in done_items)
    src = f"Ledger proposal `{pid}` (`{prop.get('problem_key', '')}`, source `{prop.get('source_entry_id', '')}`)."
    body = (
        f"## Summary\n- {prop.get('rationale') or prop.get('title')}\n\n"
        f"## Source\n- {src}\n\n"
        f"## Done when\n{done_md}\n\n"
        "## Out of scope\n- Keep edits strictly scoped to this follow-up.\n\n"
        "<details><summary>Agent Context</summary>\n\n"
        "## Files to read\n- Inspect files touched by the parent task.\n\n"
        "## Test plan\n- Run configured project checks and inline eval suite.\n\n"
        "</details>\n"
    )
    task = create_task(cfg.tasks_path, str(prop.get("title") or f"Address {prop.get('problem_key')}"), body=body)
    st = load_state(cfg.state_path, task.id)
    st.status = "ready" if ready else "draft"
    st.eval_depth = int(prop.get("eval_depth", 0)) + 1
    save_state(cfg.state_path, st)
    set_proposal_status(lpath, pid, "promoted", task_id=task.id)
    return task


def render_summary(folded: dict) -> str:
    """Render a compact Markdown summary grouped by problem_key."""
    entries = folded["entries"]
    invalid_n = sum(1 for e in entries if e["invalidated"])
    pending_n = len(folded["pending_reflection"])
    lines = [
        "# Improvement Ledger Summary",
        "",
        f"- Entries: {len(entries)} (invalidated: {invalid_n}, pending reflection: {pending_n})",
        f"- Distinct problems: {len(folded['problems'])}",
        "",
        "## Problems",
    ]
    if not folded["problems"]:
        lines.append("- (none recorded yet)")
    else:
        for p in sorted(folded["problems"].values(), key=lambda x: (-x["hits"], x["problem_key"])):
            title = f" — {p['title']}" if p["title"] else ""
            lines.append(f"- `{p['problem_key']}` (hits: {p['hits']}, entries: {', '.join(p['entry_ids'])}){title}")
    return "\n".join(lines) + "\n"
