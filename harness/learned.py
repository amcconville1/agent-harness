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
PRUNE_MIN_AFTER = 3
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


def _prune_flags(cfg: HarnessConfig) -> tuple[dict[tuple[str, str], bool], dict[str, bool]]:
    if not cfg.ledger_enabled or not cfg.resolved_ledger_path.is_file():
        return {}, {}
    try:
        impacts = compute_rule_impact(fold_ledger(read_records(cfg.resolved_ledger_path)))
    except Exception:  # noqa: BLE001 — fail-safe prompt enrichment
        return {}, {}
    by_pair: dict[tuple[str, str], bool] = {}
    by_key: dict[str, bool] = {}
    for imp in impacts:
        pk, src, flag = imp.get("problem_key", ""), imp.get("source_entry_id", ""), bool(imp.get("prune_candidate"))
        if pk:
            by_key[pk] = by_key.get(pk, False) or flag
            if src:
                by_pair[(pk, src)] = by_pair.get((pk, src), False) or flag
    return by_pair, by_key


def _is_prune_candidate(rule: dict, by_pair: dict[tuple[str, str], bool], by_key: dict[str, bool]) -> bool:
    pk, src = rule.get("problem_key", ""), rule.get("source_entry_id", "")
    if not pk:
        return False
    return by_pair[(pk, src)] if (src and (pk, src) in by_pair) else by_key.get(pk, False)


def learned_prompt_context(cfg: HarnessConfig) -> str:
    """Format current learned rules and limits for `_reflect_prompt` when opted in."""
    if not cfg.ledger_learned_doc or cfg.self_improve_mode == "off":
        return ""
    path = resolve_repo_doc(cfg.root, cfg.ledger_learned_doc)
    rules = parse_learned_rules(path.read_text(encoding="utf-8")) if path.is_file() else []
    by_pair, by_key = _prune_flags(cfg) if rules else ({}, {})
    body = "\n".join(
        f"{_format_rule(r)}{' [prune-candidate]' if _is_prune_candidate(r, by_pair, by_key) else ''}"
        for r in rules
    ) or "- (none yet)"
    return (
        f"## Learned Rules (`{cfg.ledger_learned_doc}`; cap: {MAX_LEARNED_RULES} rules, max {MAX_EDITS_PER_REFLECT} edits; "
        "may propose `delete` for stale or `[prune-candidate]` rules)\n"
        f"{body}\n"
        f'Optional `rule_edits` (max {MAX_EDITS_PER_REFLECT}): `[{{"op": "add|replace|delete", "content": "...", "anchor": "...", "rationale": "..."}}]`.\n\n'
    )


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


def _window_stats(entries: list[dict]) -> tuple[int, float, float, int]:
    if not (n := len(entries)):
        return 0, 0.0, 0.0, 0
    att = sum(int((e.get("process") or {}).get("build_attempts") or 0) for e in entries)
    rev = sum(int((e.get("process") or {}).get("review_rounds") or 0) for e in entries)
    reg = sum(1 for e in entries if e.get("verdict") == "regressed")
    return n, round(att / n, 2), round(rev / n, 2), reg


def compute_rule_impact(folded: dict) -> list[dict]:
    """Compute strictly disjoint before-vs-after process metrics per adopted rule."""
    valid = [e for e in (folded.get("entries") or []) if not e.get("invalidated")]
    out: list[dict] = []
    for rule in folded.get("adopted_rules") or []:
        r_seq = int(rule.get("seq", 0))
        src_eid, src_tid = str(rule.get("source_entry_id") or "").strip(), str(rule.get("source_task_id") or "").strip()
        nb, ab, rb, reg_b = _window_stats([e for e in valid if int(e.get("seq", 0)) < r_seq])
        na, aa, ra, reg_a = _window_stats([
            e for e in valid
            if int(e.get("seq", 0)) > r_seq
            and not (src_eid and str(e.get("id", "")) == src_eid)
            and not (src_tid and str(e.get("task_id", "")) == src_tid)
        ])
        prune = na >= PRUNE_MIN_AFTER and nb >= 1 and aa >= ab and ra >= rb and (reg_a * nb) >= (reg_b * na)
        out.append({
            "proposal_id": str(rule.get("proposal_id", "")),
            "problem_key": str(rule.get("problem_key", "")),
            "target_doc": str(rule.get("target_doc", "")),
            "source_entry_id": src_eid,
            "n_before": nb, "avg_attempts_before": ab, "avg_reviews_before": rb, "regressed_before": reg_b,
            "n_after": na, "avg_attempts_after": aa, "avg_reviews_after": ra, "regressed_after": reg_a,
            "prune_candidate": prune,
        })
    return out


def render_adopted_rules_section(impacts: list[dict]) -> list[str]:
    """Render Markdown lines for disjoint before->after adopted-rule telemetry."""
    if not impacts:
        return []
    lines = ["", "## Adopted Rules (Disjoint Before -> After)"]
    for r in impacts:
        src = f", src: {r['source_entry_id']}" if r.get("source_entry_id") else ""
        doc = f" -> `{r['target_doc']}`" if r.get("target_doc") else ""
        tag = " [prune-candidate]" if r.get("prune_candidate") else ""
        lines.append(
            f"- `{r['proposal_id']}` `{r['problem_key']}`{doc} (n: {r['n_before']} -> {r['n_after']}{src}) | "
            f"attempts: {r['avg_attempts_before']:.2f} -> {r['avg_attempts_after']:.2f}, "
            f"reviews: {r['avg_reviews_before']:.2f} -> {r['avg_reviews_after']:.2f}, "
            f"regressed: {r['regressed_before']} -> {r['regressed_after']}{tag}"
        )
    return lines
