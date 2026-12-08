"""Post-merge deterministic process rollup and async read-only Reflector."""

from __future__ import annotations

import json
from pathlib import Path
import re

from .config import HarnessConfig, TierTarget
from .git_ops import GitError, repo_snapshot
from .learned import MAX_EDITS_PER_REFLECT, learned_prompt_context
from .ledger import (
    append_entry, append_proposal, append_reflection, append_shared_entry, append_shared_reflection,
    dismissed_proposals, fold_ledger, problem_index, promote_proposal, read_records,
)
from .routing import run_tier
from .runners import run_agent
from .tasks import TaskState, extract_eval_hypothesis, list_tasks, load_state, log_event, save_run_log


_REDACT_PATTERNS = (
    re.compile(r"Traceback \(most recent call last\):[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*(?:\r?\n\S*Error[^\r\n]*)?"),
    re.compile(r"\bAssertionError\b(?::[^;\r\n]*|\([^)\r\n]*\))?"),
    re.compile(r"\bassert(?:\s+[^;\r\n]+|\([^)\r\n]*\))"),
    re.compile(r"""\b[rR](?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')"""),
    re.compile(r"\(\?[imsx-]+(?::[^)\r\n]*)?\)\S*"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{4,}|gh[pousr]_[A-Za-z0-9_]{4,}|AIza[A-Za-z0-9_-]{4,})"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}"),
    re.compile(r"""(?i)\b(?:api_?key|token)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)"""),
)


def sanitize_feedback_text(text: str, *, max_len: int = 240) -> str:
    """Strip inline regexes, assertions/tracebacks, and secret-shaped tokens; normalize whitespace."""
    s = str(text or "")
    for pat in _REDACT_PATTERNS:
        s = pat.sub("[redacted]", s)
    return " ".join(s.split())[: max(0, max_len)].rstrip()


def _iter_task_events(events_path: Path, task_id: str):
    if not events_path.is_file():
        return
    for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict) and ev.get("task") == task_id:
            yield ev


def _dedup_sanitized(items: list, limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = sanitize_feedback_text(str(raw))
        if s and s not in seen:
            seen.add(s)
            out.append(s)
            if len(out) >= limit:
                break
    return out


def extract_contrast_digest(events_path: Path, st: TaskState) -> dict:
    """Build a sanitized failure-to-pass contrast digest from events.jsonl and TaskState."""
    failed_checks: set[str] = set()
    raw_blockers: list[str] = []
    ev_feedback: list[str] = []
    for ev in _iter_task_events(events_path, st.id):
        kind = ev.get("kind")
        if kind in ("checks.end", "checks.post_rebase") and isinstance(ev.get("steps"), list):
            for step in ev["steps"]:
                if isinstance(step, dict) and step.get("ok") is False and (name := str(step.get("name") or "").strip()):
                    failed_checks.add(name)
        elif kind == "review.end" and ev.get("passed") is False and isinstance(ev.get("findings"), list):
            raw_blockers.extend(str(f) for f in ev["findings"])
        elif kind == "task.changes_requested" and ev.get("feedback"):
            ev_feedback.append(str(ev["feedback"]))
    human_feedback = _dedup_sanitized(list(st.human_feedback) if st.human_feedback else ev_feedback, 5)
    return {
        "failed_checks": sorted(failed_checks),
        "review_blockers": _dedup_sanitized(raw_blockers, 6),
        "human_feedback": human_feedback,
        "recovered": {"build_retried": st.attempts >= 2, "review_retried": st.review_rounds >= 2, "human_corrected": bool(human_feedback)},
    }


def rollup_task_telemetry(events_path: Path, st: TaskState) -> tuple[list[dict], dict]:
    """Fold eval.end attempts and deterministic process KPIs for one task from events.jsonl."""
    eval_attempts: list[dict] = []
    wall_s = 0.0
    for ev in _iter_task_events(events_path, st.id):
        kind = ev.get("kind")
        if kind in ("build.end", "review.end", "eval.end"):
            wall_s += float(ev.get("duration_s") or 0.0)
        if kind == "eval.end":
            eval_attempts.append(
                {
                    "attempt": int(ev.get("attempt") or 0),
                    "suite": str(ev.get("suite") or ""),
                    "verdict": str(ev.get("verdict") or ""),
                    "metrics": ev.get("metrics") or {},
                    "commit": str(ev.get("commit") or ""),
                    "duration_s": float(ev.get("duration_s") or 0.0),
                }
            )
    process = {
        "build_attempts": st.attempts,
        "review_rounds": st.review_rounds,
        "wall_s": round(wall_s, 2),
        "cost_usd": round(st.cost_usd, 4) if st.cost_usd > 0 else "unknown",
        "builder": st.executed_by or "unknown",
        "reviewer": st.reviewed_by or "unknown",
    }
    return eval_attempts, process


def needs_reflection_signal(cfg: HarnessConfig, st: TaskState, eval_attempts: list[dict]) -> bool:
    """Strictly deterministic reflection signal (D6, D8)."""
    return (
        st.eval_verdict in ("regressed", "invalid-eval")
        or any(a.get("verdict") in ("regressed", "invalid-eval") for a in eval_attempts)
        or st.attempts >= 2
        or bool(st.human_feedback)
        or st.review_rounds >= cfg.ledger_reflect_on_review_rounds
    )


def record_merged_task_ledger(cfg: HarnessConfig, st: TaskState, *, landed_commit: str = "") -> str | None:
    """Exception-safe post-merge deterministic ledger write (D7, D16)."""
    if not cfg.ledger_enabled:
        return None
    try:
        events_path = cfg.state_path / "events.jsonl"
        eval_attempts, process = rollup_task_telemetry(events_path, st)
        contrast = extract_contrast_digest(events_path, st)
        eval_commit = eval_attempts[-1]["commit"] if eval_attempts else ""
        merge_ref = landed_commit or st.landed_commit or st.pr_url
        task_obj = next((t for t in list_tasks(cfg.tasks_path) if t.id == st.id), None)
        predicted = extract_eval_hypothesis(task_obj.body) if task_obj is not None else ""
        entry = {
            "task_id": st.id,
            "dedup_key": f"{st.id}:{merge_ref}" if merge_ref else st.id,
            "evaluated_commit": eval_commit,
            "landed_commit": landed_commit or st.landed_commit,
            "pr_url": st.pr_url,
            "suite": st.eval_suite,
            "verdict": st.eval_verdict or "none",
            "predicted_outcome": predicted,
            "metrics": eval_attempts[-1]["metrics"] if eval_attempts else {},
            "attempts": eval_attempts,
            "process": process,
            "contrast": contrast,
            "needs_reflection": needs_reflection_signal(cfg, st, eval_attempts),
        }
        eid = append_entry(cfg.resolved_ledger_path, entry)
        if eid is not None:
            append_shared_entry(cfg.project_name, verdict=entry["verdict"], process=process, needs_reflection=entry["needs_reflection"])
        return eid
    except Exception as exc:  # noqa: BLE001 — never fail a completed merge (D7)
        log_event(cfg.state_path, "ledger.error", task=st.id, error=str(exc)[:240])
        return None


def extract_json_object(text: str) -> dict | None:
    """Extract a JSON object from raw stdout, tolerating prose and fenced code blocks (C10)."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    candidates = [cleaned]
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL | re.IGNORECASE):
        candidates.append(m.group(1))
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        candidates.append(cleaned[start : end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _pick_reflect_tier(cfg: HarnessConfig) -> TierTarget:
    cands = [c for name in ("eval", "review", "fast") if (t := cfg.tiers.get(name)) for c in t.candidates]
    if not cands:
        raise ValueError("Missing [tiers.eval], [tiers.review], or [tiers.fast] in harness.toml")
    return TierTarget(cands[0].runner, cands[0].model, fallbacks=tuple(cands[1:]))


def _reflect_prompt(cfg: HarnessConfig, entry: dict, keys: list[tuple[str, str]], dismissed: list[dict] | tuple[dict, ...] = ()) -> str:
    key_lines = "\n".join(f"- `{k}`: {t}" for k, t in keys) or "- (none yet)"
    payload = {k: entry.get(k) for k in ("task_id", "suite", "verdict", "predicted_outcome", "attempts", "process")}
    if isinstance(entry.get("contrast"), dict):
        payload["contrast"] = entry["contrast"]
    dismissed_block = ""
    if dismissed:
        d_lines = [
            f"- `{d.get('problem_key', '')}` ({d.get('id', '')}): {d.get('title', '')}"
            + (f" — reason: {d['dismiss_reason']}" if d.get("dismiss_reason") else "")
            for d in dismissed
        ]
        dismissed_block = "## Previously Dismissed Proposals (Do NOT re-propose)\n" + "\n".join(d_lines) + "\n\n"
    return (
        f"Reflect on merged task {entry.get('task_id')} (ledger {entry.get('id')}) for project {cfg.project_name}.\n"
        "You are read-only. Do NOT edit files or commit.\n"
        "Pick an existing `problem_key` from the list below if this matches, or declare a new `area/slug` key.\n"
        "Use `contrast` (if present) to infer general, reusable root causes rather than echoing raw assertions or one-off specifics.\n\n"
        f"## Existing problem_keys\n{key_lines}\n\n"
        f"{dismissed_block}"
        f"{learned_prompt_context(cfg)}"
        f"## Entry Data\n```json\n{json.dumps(payload, indent=2)}\n```\n\n"
        "Output a single JSON object with keys: "
        "`problem_key` (string `area/slug`), `title` (short 1-line problem summary), "
        "`rationale` (why the issue occurred or was fixed), `observed` (concise outcome summary), "
        "and optional `proposal` (`{title, rationale, done_when: [str]}` only if a concrete follow-up is warranted).\n"
    )


def _stage_rule_edits(cfg: HarnessConfig, entry: dict, parsed: dict, pkey: str, title: str) -> None:
    raw = parsed.get("rule_edits") if (cfg.ledger_learned_doc and cfg.self_improve_mode != "off") else None
    valid = [
        {"op": op, **{k: v for k in ("content", "anchor", "rationale") if (v := str(r.get(k, "")).strip())}}
        for r in (raw if isinstance(raw, list) else ())
        if isinstance(r, dict) and (op := str(r.get("op", "")).strip().lower()) in ("add", "replace", "delete")
        and (op == "delete" or str(r.get("content", "")).strip()) and (op == "add" or str(r.get("anchor", "")).strip())
    ][:MAX_EDITS_PER_REFLECT]
    if valid:
        append_proposal(cfg.resolved_ledger_path, {"proposal_kind": "rule", "target_doc": cfg.ledger_learned_doc, "rule_edits": valid, "problem_key": pkey, "title": title or f"Learned rule update for {pkey}", "rationale": str(parsed.get("rationale", "")).strip() or valid[0].get("rationale", ""), "source_entry_id": entry["id"], "source_task_id": str(entry.get("task_id", ""))})


def reflect_pending(cfg: HarnessConfig) -> tuple[int, int]:
    """Run read-only Reflector over flagged ledger entries outside the merge path (D7)."""
    ledger_path = cfg.resolved_ledger_path
    folded = fold_ledger(read_records(ledger_path))
    pending = folded["pending_reflection"]
    keys = problem_index(folded)
    dismissed = dismissed_proposals(folded)
    ok_count = 0
    err_count = 0

    for entry in pending:
        b_run, _, b_mod = str((entry.get("process") or {}).get("builder", "")).partition(":")
        tier = _pick_reflect_tier(cfg)
        cand_ex = (b_run, b_mod) if (cfg.review_require_different and b_mod) else None
        exclude = cand_ex if (cand_ex and any((c.runner, c.model) != cand_ex for c in tier.candidates)) else None
        prompt = _reflect_prompt(cfg, entry, keys, dismissed)
        try:
            before = repo_snapshot(cfg.root)
        except GitError:
            before = None
        res = run_tier(cfg, tier, prompt, cfg.root, readonly=True, task_id=str(entry.get("task_id", "")), exclude=exclude, invoke=run_agent)
        try:
            after = repo_snapshot(cfg.root)
        except GitError:
            after = None
        save_run_log(
            cfg.state_path, entry["id"], "reflect", 1,
            runner=res.runner, model=res.model, exit_code=res.exit_code,
            duration_s=res.duration_s, cost_usd=res.cost_usd,
            prompt=prompt, stdout=res.stdout, stderr=res.stderr,
        )
        if before is not None and after is not None and before != after:
            log_event(cfg.state_path, "reflect.error", entry=entry["id"], error="Read-only reflector modified repo")
            err_count += 1
            continue
        parsed = extract_json_object(res.stdout) if res.ok else None
        pkey = str(parsed.get("problem_key", "")).strip() if parsed else ""
        if not parsed or not pkey:
            detail = (res.stderr or res.stdout or f"exit {res.exit_code}").strip()[:200]
            log_event(cfg.state_path, "reflect.error", entry=entry["id"], error=f"Invalid reflector output: {detail}")
            err_count += 1
            continue
        title = str(parsed.get("title", "")).strip()
        append_reflection(ledger_path, entry["id"], {
            "problem_key": pkey, "title": title, "rationale": str(parsed.get("rationale", "")).strip(),
            "observed": str(parsed.get("observed", "")).strip(), "model": f"{res.runner}:{res.model}",
        })
        append_shared_reflection(cfg.project_name, problem_key=pkey, model=f"{res.runner}:{res.model}")
        prop = parsed.get("proposal")
        task_id = str(entry.get("task_id", ""))
        parent_depth = load_state(cfg.state_path, task_id).eval_depth if task_id else 0
        if cfg.self_improve_mode != "off" and isinstance(prop, dict) and prop.get("title") and parent_depth < cfg.self_improve_max_depth:
            pid = append_proposal(ledger_path, {
                "problem_key": pkey, "title": str(prop["title"]).strip(), "rationale": str(prop.get("rationale", "")).strip(),
                "done_when": [str(x) for x in (prop.get("done_when") or []) if str(x).strip()],
                "source_entry_id": entry["id"], "eval_depth": parent_depth,
            })
            if cfg.self_improve_mode == "draft":
                promote_proposal(cfg, pid, ready=False)
        _stage_rule_edits(cfg, entry, parsed, pkey, title)
        if not any(k == pkey for k, _ in keys):
            keys.append((pkey, title))
        ok_count += 1
    return ok_count, err_count
