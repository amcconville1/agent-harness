"""Post-merge deterministic process rollup and async read-only Reflector."""

from __future__ import annotations

import json
from pathlib import Path
import re

from .config import HarnessConfig, TierTarget
from .git_ops import GitError, repo_snapshot
from .ledger import (
    append_entry,
    append_proposal,
    append_reflection,
    append_shared_entry,
    append_shared_reflection,
    fold_ledger,
    problem_index,
    promote_proposal,
    read_records,
)
from .runners import run_agent
from .tasks import TaskState, extract_eval_hypothesis, list_tasks, load_state, log_event, save_run_log


def rollup_task_telemetry(events_path: Path, st: TaskState) -> tuple[list[dict], dict]:
    """Fold eval.end attempts and deterministic process KPIs for one task from events.jsonl."""
    eval_attempts: list[dict] = []
    wall_s = 0.0
    if events_path.is_file():
        for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("task") != st.id:
                continue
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
    if st.eval_verdict in ("regressed", "invalid-eval"):
        return True
    if any(a.get("verdict") in ("regressed", "invalid-eval") for a in eval_attempts):
        return True
    return st.review_rounds >= cfg.ledger_reflect_on_review_rounds


def record_merged_task_ledger(cfg: HarnessConfig, st: TaskState, *, landed_commit: str = "") -> str | None:
    """Exception-safe post-merge deterministic ledger write (D7, D16)."""
    if not cfg.ledger_enabled:
        return None
    try:
        eval_attempts, process = rollup_task_telemetry(cfg.state_path / "events.jsonl", st)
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
            "needs_reflection": needs_reflection_signal(cfg, st, eval_attempts),
        }
        eid = append_entry(cfg.resolved_ledger_path, entry)
        if eid is not None:
            append_shared_entry(
                cfg.project_name,
                verdict=entry["verdict"],
                process=process,
                needs_reflection=entry["needs_reflection"],
            )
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


def _pick_reflect_tier(cfg: HarnessConfig, builder: str) -> TierTarget:
    order = [cfg.tiers.get("eval"), cfg.tiers.get("review"), cfg.tiers.get("fast")]
    candidates = [t for t in order if t is not None]
    if not candidates:
        raise ValueError("Missing [tiers.eval], [tiers.review], or [tiers.fast] in harness.toml")
    if cfg.review_require_different and builder:
        for t in candidates:
            if f"{t.runner}:{t.model}" != builder:
                return t
    return candidates[0]


def _reflect_prompt(cfg: HarnessConfig, entry: dict, keys: list[tuple[str, str]]) -> str:
    key_lines = "\n".join(f"- `{k}`: {t}" for k, t in keys) or "- (none yet)"
    return (
        f"Reflect on merged task {entry.get('task_id')} (ledger {entry.get('id')}) for project {cfg.project_name}.\n"
        "You are read-only. Do NOT edit files or commit.\n"
        "Pick an existing `problem_key` from the list below if this matches, or declare a new `area/slug` key.\n\n"
        f"## Existing problem_keys\n{key_lines}\n\n"
        f"## Entry Data\n```json\n{json.dumps({k: entry.get(k) for k in ('task_id', 'suite', 'verdict', 'predicted_outcome', 'attempts', 'process')}, indent=2)}\n```\n\n"
        "Output a single JSON object with keys: "
        "`problem_key` (string `area/slug`), `title` (short 1-line problem summary), "
        "`rationale` (why the issue occurred or was fixed), `observed` (concise outcome summary), "
        "and optional `proposal` (`{title, rationale, done_when: [str]}` only if a concrete follow-up is warranted).\n"
    )


def reflect_pending(cfg: HarnessConfig) -> tuple[int, int]:
    """Run read-only Reflector over flagged ledger entries outside the merge path (D7)."""
    ledger_path = cfg.resolved_ledger_path
    folded = fold_ledger(read_records(ledger_path))
    pending = folded["pending_reflection"]
    keys = problem_index(folded)
    ok_count = 0
    err_count = 0

    for entry in pending:
        builder = str((entry.get("process") or {}).get("builder", ""))
        tier = _pick_reflect_tier(cfg, builder)
        prompt = _reflect_prompt(cfg, entry, keys)
        try:
            before = repo_snapshot(cfg.root)
        except GitError:
            before = None
        res = run_agent(
            cfg.runners[tier.runner],
            tier.model,
            prompt,
            cfg.root,
            readonly=True,
            timeout_s=cfg.agent_timeout_s,
            extra_env=cfg.loop_env,
        )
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
        append_reflection(
            ledger_path,
            entry["id"],
            {
                "problem_key": pkey,
                "title": title,
                "rationale": str(parsed.get("rationale", "")).strip(),
                "observed": str(parsed.get("observed", "")).strip(),
                "model": f"{tier.runner}:{tier.model}",
            },
        )
        append_shared_reflection(cfg.project_name, problem_key=pkey, model=f"{tier.runner}:{tier.model}")
        prop = parsed.get("proposal")
        task_id = str(entry.get("task_id", ""))
        parent_depth = load_state(cfg.state_path, task_id).eval_depth if task_id else 0
        if cfg.self_improve_mode != "off" and isinstance(prop, dict) and prop.get("title") and parent_depth < cfg.self_improve_max_depth:
            pid = append_proposal(
                ledger_path,
                {
                    "problem_key": pkey,
                    "title": str(prop["title"]).strip(),
                    "rationale": str(prop.get("rationale", "")).strip(),
                    "done_when": [str(x) for x in (prop.get("done_when") or []) if str(x).strip()],
                    "source_entry_id": entry["id"],
                    "eval_depth": parent_depth,
                },
            )
            if cfg.self_improve_mode == "draft":
                promote_proposal(cfg, pid, ready=False)
        if not any(k == pkey for k, _ in keys):
            keys.append((pkey, title))
        ok_count += 1
    return ok_count, err_count
