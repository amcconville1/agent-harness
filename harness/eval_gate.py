"""Deterministic eval suite runner, baseline management, and verdict logic."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time

from .config import EvalSpec, HarnessConfig
from .git_ops import GitError, git, head_sha, is_clean, match_protected, remove_worktree
from .runners import run_process_tree
from .tasks import TaskState, _atomic_write, load_state, log_event, now_iso


@dataclass(frozen=True)
class EvalResult:
    suite: str
    verdict: str  # improved | neutral | regressed | invalid-eval | not-comparable | skipped
    metrics: dict[str, float]
    sample_size: int
    commit: str
    dirty: bool
    baseline_commit: str
    duration_s: float
    summary: str
    notes: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    output_path: Path | None = None

    @property
    def exit_code(self) -> int:
        return 1 if self.verdict in ("regressed", "invalid-eval") else 0


def find_eval_spec(cfg: HarnessConfig, name: str) -> EvalSpec:
    for spec in cfg.evals:
        if spec.name == name:
            return spec
    known = ", ".join(s.name for s in cfg.evals) or "(none)"
    raise ValueError(f"Unknown eval suite {name!r}. Configured [[evals]]: {known}")


def baseline_path(state_dir: Path, suite: str) -> Path:
    return state_dir / "evals" / f"{suite}.baseline.json"


def load_baseline(state_dir: Path, suite: str) -> dict | None:
    p = baseline_path(state_dir, suite)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_baseline(state_dir: Path, suite: str, commit: str, metrics: dict[str, float]) -> Path:
    p = baseline_path(state_dir, suite)
    _atomic_write(p, json.dumps({"suite": suite, "commit": commit, "at": now_iso(), "metrics": dict(metrics)}, indent=2) + "\n")
    return p


def is_ancestor(repo: Path, ancestor_sha: str, descendant: str = "HEAD") -> bool:
    if not ancestor_sha:
        return False
    proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor_sha, descendant],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def validate_eval_payload(
    payload: object, spec: EvalSpec, eval_cwd: Path
) -> tuple[bool, dict[str, float], int, tuple[str, ...], tuple[str, ...], str]:
    """Validate an eval JSON payload against spec and artifact containment rules."""
    if not isinstance(payload, dict):
        return False, {}, 0, (), (), "eval output JSON must be an object"
    if payload.get("valid") is not True:
        return False, {}, 0, (), (), "eval reported valid != true"
    n = payload.get("sample_size")
    if isinstance(n, bool) or not isinstance(n, int) or n < spec.min_samples:
        return False, {}, 0, (), (), f"sample_size {n!r} < min_samples {spec.min_samples}"
    raw_metrics = payload.get("metrics")
    if not isinstance(raw_metrics, dict):
        return False, {}, n, (), (), "missing or invalid `metrics` object"

    metrics: dict[str, float] = {}
    for k, v in raw_metrics.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            if k in spec.metrics:
                return False, {}, n, (), (), f"metric {k!r} is non-finite or non-numeric ({v!r})"
            continue
        metrics[str(k)] = float(v)
    for req in spec.metrics:
        if req not in metrics:
            return False, {}, n, (), (), f"missing declared metric {req!r}"

    cwd_res = eval_cwd.resolve()
    raw_arts = payload.get("artifacts") or []
    if not isinstance(raw_arts, list):
        return False, metrics, n, (), (), "`artifacts` must be a list"
    artifacts: list[str] = []
    for item in raw_arts:
        if not isinstance(item, str) or not item.strip():
            return False, metrics, n, (), (), f"invalid artifact path {item!r}"
        resolved = (cwd_res / item).resolve()
        if not resolved.is_relative_to(cwd_res):
            return False, metrics, n, (), (), f"artifact {item!r} escapes eval cwd"
        if not resolved.is_file() or resolved.stat().st_size <= 0:
            return False, metrics, n, (), (), f"artifact {item!r} missing or empty"
        artifacts.append(resolved.relative_to(cwd_res).as_posix())

    raw_notes = payload.get("notes") or []
    notes = tuple(str(x) for x in raw_notes) if isinstance(raw_notes, list) else ()
    return True, metrics, n, notes, tuple(artifacts), ""


def compute_verdict(
    metrics: dict[str, float],
    spec: EvalSpec,
    baseline_metrics: dict[str, float] | None,
    *,
    comparable: bool = True,
    is_baseline: bool = False,
) -> tuple[str, str]:
    """Deterministically compare eval metrics against a stored baseline."""
    if is_baseline:
        return "neutral", "baseline saved"
    if baseline_metrics is None:
        return "neutral", "no baseline recorded"

    deltas: list[str] = []
    regressed: list[str] = []
    improved: list[str] = []
    for name, mspec in spec.metrics.items():
        if name not in baseline_metrics:
            continue
        base, cur = baseline_metrics[name], metrics[name]
        delta, tol = cur - base, mspec.tolerance
        worse = (delta < -tol) if mspec.direction == "higher" else (delta > tol)
        better = (delta > tol) if mspec.direction == "higher" else (delta < -tol)
        deltas.append(f"{name} {base:g} -> {cur:g} ({delta:+g}, tolerance {tol:g}){' [worse]' if worse else ''}")
        if worse:
            regressed.append(f"{name} {base:g}->{cur:g} ({delta:+g})")
        elif better:
            improved.append(f"{name} {base:g}->{cur:g} ({delta:+g})")
    if not comparable:
        stale = "baseline commit is not an ancestor of HEAD"
        return "not-comparable", f"{stale}: {'; '.join(deltas)}" if deltas else stale
    if regressed:
        return "regressed", "; ".join(regressed)
    if improved:
        return "improved", "; ".join(improved)
    return "neutral", "within tolerance"


def check_eval_protection(cfg: HarnessConfig, spec: EvalSpec) -> tuple[str, list[str]]:
    """Inspect repo-local file tokens in spec.command against [protected].paths."""
    try:
        tokens = shlex.split(spec.command, posix=(os.name != "nt"))
    except ValueError:
        tokens = spec.command.split()
    root_res = cfg.root.resolve()
    eval_cwd = (cfg.root / spec.cwd).resolve()
    found: list[str] = []
    for tok in tokens:
        clean = tok.strip("\"'")
        if not clean or clean.startswith("-"):
            continue
        for base in (eval_cwd, root_res):
            cand = (base / clean).resolve()
            if cand.is_file() and cand.is_relative_to(root_res):
                rel = cand.relative_to(root_res).as_posix()
                if rel not in found:
                    found.append(rel)
                break
    if not found:
        return "cannot verify", []
    protected = set(match_protected(found, cfg.protected))
    unprotected = [p for p in found if p not in protected]
    return ("protected", []) if not unprotected else ("unprotected", unprotected)


def _execute_eval_cmd(cfg: HarnessConfig, spec: EvalSpec, eval_cwd: Path, out_path: Path) -> tuple[object | None, float, str]:
    """Delete any stale output file, run spec.command, and load JSON from HARNESS_EVAL_OUT."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.unlink(missing_ok=True)
    env = {**os.environ, **cfg.loop_env, "HARNESS_EVAL_OUT": str(out_path)}
    t0 = time.monotonic()
    rc, _out, _err, timed_out = run_process_tree(spec.command, cwd=eval_cwd, env=env, shell=True, timeout_s=spec.timeout_s)
    dur = round(time.monotonic() - t0, 2)
    if timed_out:
        return None, dur, f"timed out after {spec.timeout_s}s"
    if rc != 0:
        return None, dur, f"exited with code {rc}"
    if not out_path.is_file():
        return None, dur, f"missing HARNESS_EVAL_OUT file ({out_path.name})"
    try:
        return json.loads(out_path.read_text(encoding="utf-8")), dur, ""
    except (OSError, json.JSONDecodeError) as exc:
        return None, dur, f"invalid JSON in {out_path.name}: {exc}"


def run_eval(
    cfg: HarnessConfig,
    suite: str,
    *,
    cwd: Path | None = None,
    save_as_baseline: bool = False,
    label: str = "",
    task_id: str = "",
    attempt: int = 0,
    out_path: Path | None = None,
) -> EvalResult:
    """Execute one [[evals]] suite, validate its JSON file, and compute a deterministic verdict."""
    spec = find_eval_spec(cfg, suite)
    repo_dir = (cwd or cfg.root).resolve()
    try:
        commit, dirty = head_sha(repo_dir), not is_clean(repo_dir, ignore_untracked=True)
    except GitError:
        commit, dirty = "", False
    if save_as_baseline and dirty:
        raise ValueError("Refusing --baseline on a dirty working tree (tracked changes present).")

    base = load_baseline(cfg.state_path, spec.name)
    base_commit = str(base.get("commit", "")) if base else ""

    def finish(verdict: str, summary: str, *, metrics: dict[str, float] | None = None, sample_size: int = 0,
               dur: float = 0.0, notes: tuple[str, ...] = (), artifacts: tuple[str, ...] = (),
               b_commit: str = base_commit, path: Path | None = None) -> EvalResult:
        res = EvalResult(spec.name, verdict, metrics or {}, sample_size, commit, dirty, b_commit, dur, summary, notes, artifacts, path)
        log_event(
            cfg.state_path, "eval.end", suite=res.suite, verdict=res.verdict, metrics=res.metrics,
            sample_size=res.sample_size, commit=res.commit, dirty=res.dirty, baseline_commit=res.baseline_commit,
            duration_s=res.duration_s, task=task_id, attempt=attempt, label=label,
        )
        return res

    if spec.gpu and not cfg.gpu_checks_enabled:
        return finish("skipped", "gpu checks disabled")
    if out_path is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_path = (
            cfg.state_path / "runs" / task_id / f"eval-{spec.name}-{attempt:02d}.json"
            if task_id else cfg.state_path / "runs" / "standalone" / f"eval-{spec.name}-{stamp}.json"
        )
    eval_cwd = (repo_dir / spec.cwd).resolve()
    payload, dur, err = _execute_eval_cmd(cfg, spec, eval_cwd, out_path)
    if err:
        return finish("invalid-eval", err, dur=dur, path=out_path)
    ok, metrics, sample_size, notes, artifacts, v_err = validate_eval_payload(payload, spec, eval_cwd)
    if not ok:
        return finish("invalid-eval", v_err, metrics=metrics, sample_size=sample_size, dur=dur, notes=notes, artifacts=artifacts, path=out_path)

    if save_as_baseline:
        save_baseline(cfg.state_path, spec.name, commit, metrics)
        verdict, summary = compute_verdict(metrics, spec, None, is_baseline=True)
        return finish(verdict, summary, metrics=metrics, sample_size=sample_size, dur=dur, notes=notes, artifacts=artifacts, b_commit=commit, path=out_path)

    base_metrics = base.get("metrics") if isinstance(base, dict) and isinstance(base.get("metrics"), dict) else None
    comparable = is_ancestor(repo_dir, base_commit) if (base_metrics is not None and base_commit) else True
    verdict, summary = compute_verdict(metrics, spec, base_metrics, comparable=comparable)
    return finish(verdict, summary, metrics=metrics, sample_size=sample_size, dur=dur, notes=notes, artifacts=artifacts, path=out_path)


def find_inline_eval(cfg: HarnessConfig) -> EvalSpec | None:
    if not cfg.eval_enabled:
        return None
    return next((s for s in cfg.evals if s.inline), None)


def copy_eval_artifacts(eval_cwd: Path, artifacts_dir: Path, suite: str, artifacts: tuple[str, ...]) -> list[str]:
    """Copy validated eval artifacts into `<artifacts_dir>/<suite>-<name>`."""
    if not artifacts:
        return []
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    cwd_res = eval_cwd.resolve()
    for rel in artifacts:
        src = (cwd_res / rel).resolve()
        if not src.is_relative_to(cwd_res) or not src.is_file():
            continue
        dst_name = f"{suite}-{src.name}"
        shutil.copy2(src, artifacts_dir / dst_name)
        copied.append(dst_name)
    return copied


def run_inline_eval(cfg: HarnessConfig, task_id: str, attempt: int, wt: Path) -> EvalResult | None:
    """Run the configured inline [[evals]] suite for a task worktree and copy its artifacts."""
    spec = find_inline_eval(cfg)
    if spec is None:
        return None
    res = run_eval(cfg, spec.name, cwd=wt, task_id=task_id, attempt=attempt)
    if res.artifacts:
        copy_eval_artifacts((wt / spec.cwd).resolve(), cfg.artifacts_path / task_id, spec.name, res.artifacts)
    return res


def rerun_inline_eval_after_rebase(
    cfg: HarnessConfig, st: TaskState, wt: Path, *, attempt: int, approved: bool
) -> tuple[bool, str]:
    """Refresh st.eval_* on the rebased worktree. Returns (False, msg) when an unapproved verdict must gate."""
    ev = run_inline_eval(cfg, st.id, attempt, wt)
    if ev is None:
        return True, ""
    st.eval_suite, st.eval_verdict, st.eval_summary = ev.suite, ev.verdict, ev.summary
    gated = cfg.eval_soft_gate_on_regression and ev.verdict in ("regressed", "invalid-eval", "not-comparable")
    if approved or not gated:
        return True, ""
    return False, (
        f"Post-rebase eval `{ev.suite}` {ev.verdict} ({ev.summary}). "
        f"Approve on Mission Control or `harness task approve {st.id}`."
    )


def maybe_advance_baseline(
    cfg: HarnessConfig,
    st: TaskState,
    *,
    landed_commit: str,
    approved: bool = False,
) -> bool:
    """Advance the suite baseline on merge for `improved`, or `regressed`/`not-comparable` with human approval (E8)."""
    if not st.eval_suite or not landed_commit:
        return False
    should_advance = st.eval_verdict == "improved" or (st.eval_verdict in ("regressed", "not-comparable") and approved)
    if not should_advance:
        return False
    attempt = max(1, st.attempts)
    saved_path = cfg.state_path / "runs" / st.id / f"eval-{st.eval_suite}-{attempt:02d}.json"
    if not saved_path.is_file():
        return False
    try:
        payload = json.loads(saved_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    raw_metrics = payload.get("metrics") if isinstance(payload, dict) else None
    if not isinstance(raw_metrics, dict):
        return False
    metrics = {
        str(k): float(v)
        for k, v in raw_metrics.items()
        if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
    }
    if not metrics:
        return False
    save_baseline(cfg.state_path, st.eval_suite, landed_commit, metrics)
    return True


def eval_task_commit(cfg: HarnessConfig, task_id: str, suite: str, *, label: str = "") -> EvalResult:
    """Evaluate a merged task in isolation by comparing landed_commit against its parent (C16, D10)."""
    spec = find_eval_spec(cfg, suite)
    st = load_state(cfg.state_path, task_id)
    if not st.landed_commit:
        raise ValueError(f"Task {task_id} has no landed commit recorded.")
    landed = st.landed_commit
    parent = git(cfg.root, "rev-parse", f"{landed}^")
    if spec.gpu and not cfg.gpu_checks_enabled:
        res = EvalResult(spec.name, "skipped", {}, 0, landed, False, parent, 0.0, "gpu checks disabled")
        log_event(cfg.state_path, "eval.end", suite=res.suite, verdict=res.verdict, metrics={}, sample_size=0,
                  commit=landed, dirty=False, baseline_commit=parent, duration_s=0.0, task=task_id, attempt=0, label=label)
        return res

    wt_root = cfg.resolved_worktree_dir
    wt_root.mkdir(parents=True, exist_ok=True)
    base_wt = wt_root / f"_eval-{task_id}-base"
    head_wt = wt_root / f"_eval-{task_id}-head"
    for p in (base_wt, head_wt):
        if p.exists():
            remove_worktree(cfg.root, p)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = cfg.state_path / "runs" / task_id
    base_out = out_dir / f"eval-{spec.name}-parent-{stamp}.json"
    head_out = out_dir / f"eval-{spec.name}-landed-{stamp}.json"
    try:
        git(cfg.root, "worktree", "add", "--detach", str(base_wt), parent)
        git(cfg.root, "worktree", "add", "--detach", str(head_wt), landed)
        b_cwd, h_cwd = (base_wt / spec.cwd).resolve(), (head_wt / spec.cwd).resolve()
        b_pay, b_dur, b_err = _execute_eval_cmd(cfg, spec, b_cwd, base_out)
        h_pay, h_dur, h_err = _execute_eval_cmd(cfg, spec, h_cwd, head_out)
        dur = round(b_dur + h_dur, 2)
        if b_err or h_err:
            err = f"parent: {b_err}" if b_err else f"landed: {h_err}"
            res = EvalResult(spec.name, "invalid-eval", {}, 0, landed, False, parent, dur, err, output_path=head_out)
        else:
            b_ok, b_met, _, _, _, b_verr = validate_eval_payload(b_pay, spec, b_cwd)
            h_ok, h_met, h_n, h_notes, h_arts, h_verr = validate_eval_payload(h_pay, spec, h_cwd)
            if not b_ok or not h_ok:
                err = f"parent: {b_verr}" if not b_ok else f"landed: {h_verr}"
                res = EvalResult(spec.name, "invalid-eval", h_met, h_n, landed, False, parent, dur, err,
                                 notes=h_notes, artifacts=h_arts, output_path=head_out)
            else:
                if h_arts:
                    copy_eval_artifacts(h_cwd, cfg.artifacts_path / task_id, spec.name, h_arts)
                verdict, summary = compute_verdict(h_met, spec, b_met, comparable=True)
                res = EvalResult(spec.name, verdict, h_met, h_n, landed, False, parent, dur, summary,
                                 notes=h_notes, artifacts=h_arts, output_path=head_out)
    finally:
        remove_worktree(cfg.root, base_wt)
        remove_worktree(cfg.root, head_wt)

    log_event(cfg.state_path, "eval.end", suite=res.suite, verdict=res.verdict, metrics=res.metrics,
              sample_size=res.sample_size, commit=landed, dirty=False, baseline_commit=parent,
              duration_s=res.duration_s, task=task_id, attempt=0, label=label)
    return res
