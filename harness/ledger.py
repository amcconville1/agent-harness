"""Append-only improvement ledger with read-time folding and human quarantine."""

from __future__ import annotations

import json
from pathlib import Path

from .git_ops import file_lock
from .tasks import now_iso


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
    """Fold append-only ledger records into entries, problem groups, and pending reflections."""
    entries: dict[str, dict] = {}
    order: list[str] = []
    dedup_keys: set[str] = set()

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
    return {
        "entries": ordered_entries,
        "entries_by_id": entries,
        "dedup_keys": dedup_keys,
        "problems": folded_problems,
        "pending_reflection": pending_reflection,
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
