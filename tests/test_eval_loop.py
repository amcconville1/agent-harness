"""Unit and end-to-end tests for the PR 2 Stage 6 inline eval gate and baseline advancement."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

import pytest

from harness.config import ConfigError, HarnessConfig, load_config
from harness.eval_gate import copy_eval_artifacts, load_baseline, maybe_advance_baseline, run_eval, save_baseline
from harness.git_ops import changed_files, ensure_worktree
from harness.loop import _evaluate_human_gate, _gate_and_merge, approve_task, run_task
from harness.tasks import Task, TaskState, create_task, load_state, render_pr_summary, save_state


def test_config_single_inline_eval_enforced(tmp_path: Path) -> None:
    (tmp_path / "harness.toml").write_text(
        '[project]\nname = "demo"\n[eval]\nenabled = true\n'
        '[[evals]]\nname = "a"\ninline = true\ncommand = "echo 1"\n'
        '[[evals]]\nname = "b"\ninline = true\ncommand = "echo 2"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="inline = true"):
        load_config(tmp_path)


def test_unified_human_gate_pure(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        root=tmp_path,
        project_name="demo",
        protected=("harness.toml",),
        visual_gate_paths=("assets/**",),
        eval_enabled=True,
        eval_soft_gate_on_regression=True,
    )
    task = Task(id="T-001", title="Test")

    # Eval-only regression / invalid-eval / not-comparable -> gate_reason == "eval" (E10)
    for verdict in ("regressed", "invalid-eval", "not-comparable"):
        reason, _, _, note = _evaluate_human_gate(
            cfg, task, ["src/a.py"], eval_verdict=verdict, eval_suite="fast", eval_summary="score dropped"
        )
        assert reason == "eval"
        assert f"Eval `fast` {verdict} (score dropped)." in note

    # --approve-protected does NOT skip eval gate (D2)
    reason, _, _, note = _evaluate_human_gate(
        cfg, task, ["harness.toml"], approved_protected=True, eval_verdict="regressed", eval_suite="fast"
    )
    assert reason == "eval" and "Touches protected" not in note

    # Protected + regressed combines both details into one approval note (C3)
    reason, prot, _, note = _evaluate_human_gate(
        cfg, task, ["harness.toml"], eval_verdict="regressed", eval_suite="fast", eval_summary="q 8->7"
    )
    assert reason == "protected" and prot == ["harness.toml"]
    assert "Touches protected paths" in note and "Eval `fast` regressed" in note

    # Non-gating verdicts pass through cleanly
    for verdict in ("improved", "neutral", "skipped", ""):
        reason, _, _, _ = _evaluate_human_gate(cfg, task, ["src/a.py"], eval_verdict=verdict, eval_suite="fast")
        assert reason == ""
    cfg_off = replace(cfg, eval_soft_gate_on_regression=False)
    assert _evaluate_human_gate(cfg_off, task, ["src/a.py"], eval_verdict="not-comparable")[0] == ""

    # PR summary renders eval line and human review note
    for verdict in ("regressed", "not-comparable"):
        st = TaskState(id="T-001", eval_suite="fast", eval_verdict=verdict, eval_summary="q 8->7")
        summary = render_pr_summary(task, st)
        assert f"- Eval (`fast`): {verdict} — q 8->7" in summary
        assert f"Eval `fast` {verdict} (q 8->7) (approve via Mission Control or `harness task approve T-001`)" in summary
        assert "not comparable" not in summary


def test_maybe_advance_baseline_and_artifact_copy_pure(tmp_path: Path) -> None:
    cfg = HarnessConfig(root=tmp_path, project_name="demo")
    saved = cfg.state_path / "runs" / "T-001" / "eval-fast-01.json"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps({"metrics": {"quality": 9.2}}), encoding="utf-8")

    # Neutral never advances baseline (D1)
    st_neu = TaskState(id="T-001", attempts=1, eval_suite="fast", eval_verdict="neutral")
    assert not maybe_advance_baseline(cfg, st_neu, landed_commit="aaa111", approved=True)
    assert load_baseline(cfg.state_path, "fast") is None

    # Regressed / not-comparable advance to the focus-branch tip only with approval (E8)
    for verdict, tip in (("regressed", "bbb222"), ("not-comparable", "ddd444")):
        st_gated = TaskState(id="T-001", attempts=1, eval_suite="fast", eval_verdict=verdict)
        before = load_baseline(cfg.state_path, "fast")
        assert not maybe_advance_baseline(cfg, st_gated, landed_commit=tip, approved=False)
        assert load_baseline(cfg.state_path, "fast") == before
        assert maybe_advance_baseline(cfg, st_gated, landed_commit=tip, approved=True)
        base = load_baseline(cfg.state_path, "fast")
        assert base is not None and base["commit"] == tip and base["metrics"] == {"quality": 9.2}

    # Improved advances even without human approval
    saved.write_text(json.dumps({"metrics": {"quality": 9.8}}), encoding="utf-8")
    st_imp = TaskState(id="T-001", attempts=1, eval_suite="fast", eval_verdict="improved")
    assert maybe_advance_baseline(cfg, st_imp, landed_commit="ccc333", approved=False)
    base2 = load_baseline(cfg.state_path, "fast")
    assert base2 is not None and base2["commit"] == "ccc333" and base2["metrics"] == {"quality": 9.8}

    # Artifact copy prefixes suite name and skips escaping paths (D17)
    eval_cwd = tmp_path / "wt"
    eval_cwd.mkdir()
    (eval_cwd / "report.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    copied = copy_eval_artifacts(eval_cwd, tmp_path / "arts", "fast", ("report.txt", "../secret.txt"))
    assert copied == ["fast-report.txt"]
    assert (tmp_path / "arts" / "fast-report.txt").read_text(encoding="utf-8") == "ok"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _setup_eval_repo(tmp_path: Path) -> HarnessConfig:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")

    (repo / "scripts").mkdir()
    (repo / "scripts" / "probe.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "data = json.loads(Path('score.json').read_text(encoding='utf-8'))\n"
        "Path('report.txt').write_text('artifact', encoding='utf-8')\n"
        "Path(os.environ['HARNESS_EVAL_OUT']).write_text(json.dumps("
        "{'schema': 1, 'suite': 'fast-probe', 'valid': True, 'sample_size': 1, "
        "'metrics': data, 'artifacts': ['report.txt']}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (repo / "scripts" / "mock_builder.py").write_text(
        "import json, subprocess, sys\nfrom pathlib import Path\n"
        "prompt = Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        "val = 9.0 if 'IMPROVE' in prompt else 7.5\n"
        "Path('score.json').write_text(json.dumps({'quality': val}), encoding='utf-8')\n"
        "subprocess.run(['git', 'add', 'score.json'], check=True)\n"
        "subprocess.run(['git', 'commit', '-m', f'set quality {val}'], check=True)\n",
        encoding="utf-8",
    )
    (repo / "score.json").write_text(json.dumps({"quality": 8.0}), encoding="utf-8")
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\n'
        f'worktree_dir = "{(tmp_path / "wt").as_posix()}"\n'
        '[protected]\npaths = ["harness.toml", "scripts/**"]\n'
        '[eval]\nenabled = true\nsoft_gate_on_regression = true\n'
        '[runners.mock]\nkind = "shell"\n'
        f'command = "{py}"\n'
        'args = ["scripts/mock_builder.py", "{prompt_file}"]\n'
        '[tiers.build]\nrunner = "mock"\nmodel = "m1"\n'
        '[[evals]]\nname = "fast-probe"\ninline = true\n'
        f'command = "{py} scripts/probe.py"\nmin_samples = 1\n'
        '[evals.metrics]\nquality = { direction = "higher", tolerance = 0.2 }\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    return load_config(repo)


def test_not_comparable_pauses_and_approval_reanchors_baseline(tmp_path: Path) -> None:
    cfg = _setup_eval_repo(tmp_path)
    save_baseline(cfg.state_path, "fast-probe", "0" * 40, {"quality": 8.0})

    task = create_task(cfg.tasks_path, "IMPROVE quality", body="## Summary\n- IMPROVE\n")
    st = run_task(cfg, task)
    assert st.status == "needs-human" and st.gate_reason == "eval" and st.eval_verdict == "not-comparable"
    entry = "quality 8 -> 9 (+1, tolerance 0.2)"
    assert entry in load_state(cfg.state_path, task.id).note
    assert entry in (cfg.state_path / "summaries" / f"{task.id}.md").read_text(encoding="utf-8")
    assert load_baseline(cfg.state_path, "fast-probe")["commit"] == "0" * 40

    ok, done, err = approve_task(cfg, task.id)
    assert ok and err == "" and done.status == "done" and done.landed_commit
    base = load_baseline(cfg.state_path, "fast-probe")
    assert base is not None and base["commit"] == done.landed_commit and base["metrics"] == {"quality": 9.0}


def test_inline_eval_gate_e2e(tmp_path: Path) -> None:
    cfg = _setup_eval_repo(tmp_path)
    assert run_eval(cfg, "fast-probe", save_as_baseline=True).verdict == "neutral"

    # Flow A: improved -> auto-merges, copies suite-prefixed artifact, advances baseline to landed_commit
    t1 = create_task(cfg.tasks_path, "IMPROVE quality", body="## Summary\n- IMPROVE\n")
    st1 = run_task(cfg, t1)
    assert st1.status == "done" and st1.eval_verdict == "improved" and st1.landed_commit
    assert (cfg.artifacts_path / t1.id / "fast-probe-report.txt").is_file()
    base1 = load_baseline(cfg.state_path, "fast-probe")
    assert base1 is not None and base1["metrics"] == {"quality": 9.0} and base1["commit"] == st1.landed_commit

    # Flow B: regressed -> pauses in needs-human (gate_reason == "eval"), even with approved_protected=True
    t2 = create_task(cfg.tasks_path, "REGRESS quality", body="## Summary\n- REGRESS\n")
    st2 = run_task(cfg, t2, approved_protected=True)
    assert st2.status == "needs-human" and st2.gate_reason == "eval" and st2.eval_verdict == "regressed"
    # Baseline must NOT have moved yet
    assert load_baseline(cfg.state_path, "fast-probe")["metrics"] == {"quality": 9.0}

    # Single approve_task merges without --force and advances baseline to post-merge tip (E8, E10)
    ok, st2_done, err = approve_task(cfg, t2.id)
    assert ok and err == "" and st2_done.status == "done" and st2_done.landed_commit
    base2 = load_baseline(cfg.state_path, "fast-probe")
    assert base2 is not None and base2["metrics"] == {"quality": 7.5} and base2["commit"] == st2_done.landed_commit
    assert load_state(cfg.state_path, t2.id).status == "done"


def test_post_rebase_reruns_inline_eval_before_baseline_advance(tmp_path: Path) -> None:
    cfg = _setup_eval_repo(tmp_path)

    def advance_main(penalty: float) -> str:
        (cfg.root / "penalty.json").write_text(json.dumps(penalty), encoding="utf-8")
        _git(cfg.root, "add", "penalty.json")
        _git(cfg.root, "commit", "-m", f"penalty {penalty}")
        return _git(cfg.root, "rev-parse", "main")

    # Quality now depends on both the task's score.json and main's penalty.json
    probe = cfg.root / "scripts" / "probe.py"
    load = "data = json.loads(Path('score.json').read_text(encoding='utf-8'))\n"
    src = probe.read_text(encoding="utf-8")
    assert load in src
    probe.write_text(src.replace(load, load + "data['quality'] -= json.loads(Path('penalty.json').read_text())\n"), encoding="utf-8")
    _git(cfg.root, "add", "scripts/probe.py")
    advance_main(0.0)
    run_eval(cfg, "fast-probe", save_as_baseline=True)
    before = load_baseline(cfg.state_path, "fast-probe")

    task = create_task(cfg.tasks_path, "IMPROVE quality")
    wt, branch = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, task.id, cfg.focus_branch)
    (wt / "score.json").write_text(json.dumps({"quality": 9.0}), encoding="utf-8")
    _git(wt, "commit", "-am", "quality 9")
    files = changed_files(wt, cfg.focus_branch)

    # approved=False: improved before the rebase, regressed after it -> eval pause, nothing lands
    tip = advance_main(3.0)
    st = TaskState(id=task.id, status="running", branch=branch, attempts=1)
    status, st, feedback = _gate_and_merge(cfg, task, st, wt, branch, files, [], [])
    assert (status, feedback) == ("paused", "")
    saved = load_state(cfg.state_path, task.id)
    assert (saved.status, saved.gate_reason, saved.eval_verdict) == ("needs-human", "eval", "regressed")
    for part in ("fast-probe", "regressed", "quality 8->6", f"harness task approve {task.id}"):
        assert part in saved.note
    assert _git(cfg.root, "rev-parse", "main") == tip
    assert load_baseline(cfg.state_path, "fast-probe") == before

    # A checkout approval is not an eval approval, so the fresh verdict gates again
    saved.gate_reason = "checkout"
    save_state(cfg.state_path, saved)
    tip = advance_main(3.5)
    ok, _st, err = approve_task(cfg, task.id)
    assert ok is False and "quality 8->5.5" in err
    assert load_state(cfg.state_path, task.id).gate_reason == "eval"
    assert _git(cfg.root, "rev-parse", "main") == tip

    # approved=True: lands despite the regression and anchors the post-rebase metric
    advance_main(4.0)
    ok, done, err = approve_task(cfg, task.id)
    assert ok is True, err
    assert done.status == "done" and done.landed_commit == _git(cfg.root, "rev-parse", "main")
    assert done.eval_verdict == "regressed" and "quality 8->5" in done.eval_summary
    base = load_baseline(cfg.state_path, "fast-probe")
    assert base is not None and base["commit"] == done.landed_commit and base["metrics"] == {"quality": 5.0}
