"""Bounded `HARNESS:LEARNED` Markdown rule engine and human-gated adoption."""

from __future__ import annotations

from contextlib import nullcontext
import difflib
from pathlib import Path
import re
from typing import TYPE_CHECKING

from .git_ops import file_lock
from .ledger import append_rule_adoption, fold_ledger, read_records, set_proposal_status
from .tasks import _atomic_write

if TYPE_CHECKING:
    from .config import HarnessConfig

LEARNED_START = "<!-- HARNESS:LEARNED START -->"
LEARNED_END = "<!-- HARNESS:LEARNED END -->"
MAX_LEARNED_RULES = 15
MAX_EDITS_PER_REFLECT = 2
_BULLET_RE = re.compile(r"^\s*-\s+(.*)$")
_TAG_RE = re.compile(r"\s*\[key:([^\s\]]+)(?:\s+src:([^\s\]]+))?\]\s*$")


def resolve_repo_doc(root: Path, rel: str) -> Path:
    """Validate that `rel` is a repo-relative path resolving strictly inside `root`."""
    raw = str(rel or "").strip()
    p = Path(raw)
    if not raw or "\x00" in raw or p.is_absolute() or p.drive or p.anchor or ".." in p.parts:
        raise ValueError(f"Path {rel!r} must be a non-empty repo-relative path without '..'.")
    root_res = root.resolve()
    target = (root_res / p).resolve()
    if not target.is_relative_to(root_res) or target == root_res:
        raise ValueError(f"Path {rel!r} resolves outside repository root.")
    return target


def _find_markers(doc: str) -> tuple[int, int] | None:
    s, e = doc.find(LEARNED_START), doc.find(LEARNED_END)
    if s == -1 and e == -1:
        return None
    if s == -1 or e == -1 or e < s or doc.count(LEARNED_START) > 1 or doc.count(LEARNED_END) > 1:
        raise ValueError("Malformed HARNESS:LEARNED marker block.")
    return s, e


def _norm(text: str) -> str:
    return " ".join(text.split()).lower()


def _parse_item(raw: str, *, key: str = "", src: str = "") -> dict:
    cleaned = " ".join(re.sub(r"^\s*[-*]\s+", "", raw).split())
    m = _TAG_RE.search(cleaned)
    return {"text": cleaned[: m.start()].rstrip(), "problem_key": m.group(1), "source_entry_id": m.group(2) or src} if m else {"text": cleaned, "problem_key": str(key or ""), "source_entry_id": str(src or "")}


def _format_rule(rule: dict) -> str:
    text = " ".join(str(rule.get("text") or rule.get("content") or "").split())
    pk, src = str(rule.get("problem_key", "")).strip(), str(rule.get("source_entry_id", "")).strip()
    tag = f" [key:{pk} src:{src}]" if pk and src else (f" [key:{pk}]" if pk else "")
    return f"- {text}{tag}" if text else ""


def parse_learned_rules(doc: str) -> list[dict]:
    """Extract single-line `- ...` items inside the marker block, collapsing continuations."""
    if (bounds := _find_markers(doc)) is None:
        return []
    items: list[str] = []
    active = False
    for line in doc[bounds[0] + len(LEARNED_START) : bounds[1]].splitlines():
        if m := _BULLET_RE.match(line):
            items.append(m.group(1).strip())
            active = True
        elif not line.strip():
            active = False
        elif active:
            items[-1] += " " + line.strip()
    return [it for raw in items if (it := _parse_item(raw))["text"]]


def splice_learned_block(doc: str, rules: list[dict]) -> str:
    """Replace only the marked region (or append cleanly at EOF), preserving surrounding bytes."""
    bounds = _find_markers(doc)
    block = "\n".join([LEARNED_START, *(ln for r in rules if (ln := _format_rule(r))), LEARNED_END])
    if bounds is not None:
        return doc[: bounds[0]] + block + doc[bounds[1] + len(LEARNED_END) :]
    sep = "" if (not doc or doc.endswith("\n\n")) else ("\n" if doc.endswith("\n") else "\n\n")
    return f"{doc}{sep}{block}\n"


def _apply_one(rules: list[dict], edit: dict, max_rules: int) -> str | None:
    op = str(edit.get("op", "")).strip().lower()
    if op not in ("add", "replace", "delete"):
        return "invalid_op"
    idx: int | None = None
    if op != "add":
        if not (anchor := _norm(str(edit.get("anchor", "")))):
            return "missing_anchor"
        if (idx := next((i for i, r in enumerate(rules) if anchor in _norm(_format_rule(r)[2:])), None)) is None:
            return "no_match"
        if op == "delete":
            rules.pop(idx)
            return None
    base = rules[idx] if idx is not None else {}
    item = _parse_item(str(edit.get("content", "")), key=str(edit.get("problem_key") or base.get("problem_key", "")), src=str(edit.get("source_entry_id") or base.get("source_entry_id", "")))
    if not item["text"]:
        return "empty_content"
    if any(_norm(r["text"]) == _norm(item["text"]) for r in rules):
        return "duplicate"
    if op == "add" and len(rules) >= max_rules:
        return "rule_cap"
    rules.append(item) if op == "add" else rules.__setitem__(idx, item)
    return None


def apply_rule_edits(doc: str, edits: list[dict], *, max_rules: int = MAX_LEARNED_RULES, max_edits: int = MAX_EDITS_PER_REFLECT) -> tuple[str, list[dict], list[dict]]:
    """Apply bounded add/replace/delete rule edits; return `(new_doc, applied, unmatched)`."""
    rules, applied, unmatched = parse_learned_rules(doc), [], []
    for edit in edits:
        row = edit if isinstance(edit, dict) else {"raw": edit}
        reason = "edit_budget" if len(applied) >= max_edits else ("invalid_edit" if not isinstance(edit, dict) else _apply_one(rules, edit, max_rules))
        unmatched.append({**row, "reason": reason}) if reason else applied.append(dict(edit))
    return (splice_learned_block(doc, rules) if applied else doc), applied, unmatched


def learned_prompt_context(cfg: HarnessConfig) -> str:
    """Format current learned rules and limits for `_reflect_prompt` when opted in."""
    if not cfg.ledger_learned_doc or cfg.self_improve_mode == "off":
        return ""
    path = resolve_repo_doc(cfg.root, cfg.ledger_learned_doc)
    body = "\n".join(_format_rule(r) for r in (parse_learned_rules(path.read_text(encoding="utf-8")) if path.is_file() else [])) or "- (none yet)"
    return f'## Learned Rules (`{cfg.ledger_learned_doc}`; cap: {MAX_LEARNED_RULES} rules, max {MAX_EDITS_PER_REFLECT} edits)\n{body}\nOptional `rule_edits` (max {MAX_EDITS_PER_REFLECT}): `[{{"op": "add|replace|delete", "content": "...", "anchor": "...", "rationale": "..."}}]`.\n\n'


def adopt_rule_proposal(cfg: HarnessConfig, pid: str, *, dry_run: bool = False) -> dict:
    """Preview (`dry_run=True`) or atomically adopt an open `rule` proposal into `target_doc`."""
    lpath = cfg.resolved_ledger_path
    prop = fold_ledger(read_records(lpath))["proposals_by_id"].get(pid)
    if prop is None:
        raise ValueError(f"Proposal {pid!r} not found.")
    if prop.get("status") != "proposed":
        raise ValueError(f"Proposal {pid!r} is already {prop.get('status')!r}.")
    if prop.get("proposal_kind", "ticket") != "rule":
        raise ValueError(f"Proposal {pid!r} is not a rule proposal; use `harness ledger promote {pid}`.")
    rel_doc = str(prop.get("target_doc") or cfg.ledger_learned_doc or "").strip()
    target = resolve_repo_doc(cfg.root, rel_doc)
    pkey, src_eid = str(prop.get("problem_key", "")).strip(), str(prop.get("source_entry_id", "")).strip()
    edits = [{**e, "problem_key": e.get("problem_key") or pkey, "source_entry_id": e.get("source_entry_id") or src_eid} if isinstance(e, dict) else e for e in (prop.get("rule_edits") or [])]
    with (nullcontext() if dry_run else file_lock(cfg.state_path / "learned.lock")):
        old_doc = target.read_text(encoding="utf-8") if target.is_file() else ""
        new_doc, applied, unmatched = apply_rule_edits(old_doc, edits)
        if not dry_run:
            if not applied:
                raise ValueError(f"Proposal {pid!r} produced no applicable rule edits.")
            _atomic_write(target, new_doc)
    if not dry_run:
        append_rule_adoption(lpath, {"proposal_id": pid, "problem_key": pkey, "source_entry_id": src_eid, "source_task_id": str(prop.get("source_task_id", "")), "target_doc": rel_doc, "applied_edits": applied})
        set_proposal_status(lpath, pid, "adopted")
    diff = "".join(difflib.unified_diff(old_doc.splitlines(keepends=True), new_doc.splitlines(keepends=True), fromfile=f"a/{rel_doc}", tofile=f"b/{rel_doc}"))
    return {"diff": diff, "applied": applied, "unmatched": unmatched, "target_doc": rel_doc}
