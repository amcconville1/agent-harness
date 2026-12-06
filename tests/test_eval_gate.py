"""Unit and end-to-end tests for [[evals]] config, deterministic verdicts, and `harness eval`."""

from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys

import pytest

from harness.cli import main as cli_main
from harness.config import ConfigError, EvalSpec, HarnessConfig, MetricSpec, STARTER_TOML, load_config
from harness.eval_gate import (
    baseline_path,
    check_eval_protection,
    compute_verdict,
    load_baseline,
    run_eval,
    validate_eval_payload,
)


def _spec(**overrides) -> EvalSpec:
    defaults = dict(
        name="fast-probe",
        command="python scripts/probe.py",
        min_samples=2,
        metrics={
            "quality": MetricSpec(direction="higher", tolerance=0.2),
            "turns": MetricSpec(direction="lower", tolerance=1.0),
        },
    )
    defaults.update(overrides)
    return EvalSpec(**defaults)


def test_config_evals_parsing_and_validation(tmp_path: Path) -> None:
    (tmp_path / "harness.toml").write_text(
        STARTER_TOML.format(name="demo", branch="main")
        + '\n[[evals]]\nname = "probe"\ncommand = "python p.py"\nmin_samples = 3\n'
        + '[evals.metrics]\nscore = { direction = "higher", tolerance = 0.5 }\n',
        encoding="utf-8",
    )
    cfg = load_config(tmp_path)
    assert len(cfg.evals) == 1
    assert cfg.evals[0].name == "probe"
    assert cfg.evals[0].min_samples == 3
    assert cfg.evals[0].metrics["score"] == MetricSpec(direction="higher", tolerance=0.5)

    for bad_block in (
        '[[evals]]\nname = "a"\ncommand = "echo 1"\n[[evals]]\nname = "a"\ncommand = "echo 2"\n',
        '[[evals]]\nname = "a"\ncommand = "echo 1"\n[evals.metrics]\nx = { direction = "sideways" }\n',
        '[[evals]]\nname = "a"\ncommand = "echo 1"\n[evals.metrics]\nx = { direction = "higher", tolerance = -1.0 }\n',
        '[[evals]]\nname = "a"\ncommand = "echo 1"\n[evals.metrics]\nx = { direction = "higher", tolerance = nan }\n',
        '[[evals]]\nname = "a"\ncommand = "echo 1"\n[evals.metrics]\nx = { direction = "higher", tolerance = true }\n',
    ):
        (tmp_path / "harness.toml").write_text(f'[project]\nname = "demo"\n{bad_block}', encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(tmp_path)


def test_validate_eval_payload_pure(tmp_path: Path) -> None:
    spec = _spec()
    art = tmp_path / "out.txt"
    art.write_text("ok", encoding="utf-8")
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    outside = tmp_path.parent / "escape.txt"
    outside.write_text("nope", encoding="utf-8")

    ok, metrics, n, notes, arts, err = validate_eval_payload(
        {"valid": True, "sample_size": 3, "metrics": {"quality": 8.5, "turns": 10}, "artifacts": ["out.txt"], "notes": ["hi"]},
        spec,
        tmp_path,
    )
    assert ok and err == "" and n == 3 and metrics == {"quality": 8.5, "turns": 10.0}
    assert notes == ("hi",) and arts == ("out.txt",)

    bad_cases = [
        {"valid": False, "sample_size": 3, "metrics": {"quality": 8, "turns": 10}},
        {"valid": True, "sample_size": 1, "metrics": {"quality": 8, "turns": 10}},
        {"valid": True, "sample_size": 3, "metrics": {"quality": 8}},
        {"valid": True, "sample_size": 3, "metrics": {"quality": math.nan, "turns": 10}},
        {"valid": True, "sample_size": 3, "metrics": {"quality": math.inf, "turns": 10}},
        {"valid": True, "sample_size": 3, "metrics": {"quality": True, "turns": 10}},
        {"valid": True, "sample_size": 3, "metrics": {"quality": 8, "turns": 10}, "artifacts": ["missing.txt"]},
        {"valid": True, "sample_size": 3, "metrics": {"quality": 8, "turns": 10}, "artifacts": ["empty.txt"]},
        {"valid": True, "sample_size": 3, "metrics": {"quality": 8, "turns": 10}, "artifacts": ["../escape.txt"]},
    ]
    for payload in bad_cases:
        ok, *_ = validate_eval_payload(payload, spec, tmp_path)
        assert not ok, f"Expected invalid for {payload!r}"


def test_compute_verdict_pure() -> None:
    spec = _spec()
    base = {"quality": 8.0, "turns": 10.0}

    assert compute_verdict({"quality": 8.0, "turns": 10.0}, spec, None)[0] == "neutral"
    assert compute_verdict({"quality": 8.0, "turns": 10.0}, spec, base, is_baseline=True)[0] == "neutral"
    assert compute_verdict({"quality": 5.0, "turns": 20.0}, spec, base, comparable=False)[0] == "not-comparable"
    # Within tolerance band
    assert compute_verdict({"quality": 7.85, "turns": 10.9}, spec, base)[0] == "neutral"
    # Improved beyond tolerance
    assert compute_verdict({"quality": 8.5, "turns": 10.0}, spec, base)[0] == "improved"
    assert compute_verdict({"quality": 8.0, "turns": 8.5}, spec, base)[0] == "improved"
    # Regressed takes precedence even when another metric improved
    assert compute_verdict({"quality": 9.5, "turns": 12.0}, spec, base)[0] == "regressed"
    assert compute_verdict({"quality": 7.5, "turns": 10.0}, spec, base)[0] == "regressed"
    # Missing metric in older baseline is treated as neutral (D18)
    assert compute_verdict({"quality": 8.0, "turns": 99.0}, spec, {"quality": 8.0})[0] == "neutral"


def test_not_comparable_summary_lists_metric_deltas() -> None:
    prefix = "baseline commit is not an ancestor of HEAD"
    spec = _spec(metrics={
        "total_py_loc": MetricSpec(direction="lower", tolerance=250),
        "quality": MetricSpec(direction="higher", tolerance=0.2),
    })

    def summary(loc: float, quality: float, base: dict[str, float]) -> str:
        verdict, text = compute_verdict({"total_py_loc": loc, "quality": quality}, spec, base, comparable=False)
        assert verdict == "not-comparable"
        return text

    # A metric absent from the baseline is skipped
    assert summary(5152, 8, {"total_py_loc": 5062}) == f"{prefix}: total_py_loc 5062 -> 5152 (+90, tolerance 250)"
    assert summary(5400, 8, {"total_py_loc": 5062}) == f"{prefix}: total_py_loc 5062 -> 5400 (+338, tolerance 250) [worse]"
    # `[worse]` follows each metric's direction; a large improvement is not marked
    assert summary(4000, 7.5, {"total_py_loc": 5062, "quality": 8}) == (
        f"{prefix}: total_py_loc 5062 -> 4000 (-1062, tolerance 250); quality 8 -> 7.5 (-0.5, tolerance 0.2) [worse]"
    )
    # No configured metric in the baseline -> plain prefix
    assert summary(5152, 8, {"other": 1.0}) == prefix
    assert summary(5152, 8, {}) == prefix


def test_check_eval_protection(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "probe.py").write_text("print(1)\n", encoding="utf-8")
    cfg = HarnessConfig(root=tmp_path, project_name="demo", protected=("scripts/**",))
    assert check_eval_protection(cfg, _spec(command="python scripts/probe.py")) == ("protected", [])
    cfg_unprot = HarnessConfig(root=tmp_path, project_name="demo", protected=("harness.toml",))
    assert check_eval_protection(cfg_unprot, _spec(command="python scripts/probe.py")) == (
        "unprotected",
        ["scripts/probe.py"],
    )
    assert check_eval_protection(cfg, _spec(command="cargo test --test probes")) == ("cannot verify", [])


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def test_standalone_eval_e2e(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")

    (repo / "scripts").mkdir()
    (repo / "scripts" / "probe.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "print('noisy stdout that must be ignored')\n"
        "data = json.loads(Path('score.json').read_text(encoding='utf-8'))\n"
        "Path('report.txt').write_text('artifact ok', encoding='utf-8')\n"
        "out = Path(os.environ['HARNESS_EVAL_OUT'])\n"
        "out.write_text(json.dumps({'schema': 1, 'suite': 'fast-probe', 'valid': True, 'sample_size': 3, "
        "'metrics': data, 'artifacts': ['report.txt'], 'notes': ['ran ok']}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (repo / "score.json").write_text(json.dumps({"quality": 8.0, "turns": 10.0}), encoding="utf-8")
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\n'
        '[protected]\npaths = ["harness.toml"]\n'
        '[[evals]]\nname = "fast-probe"\n'
        f'command = "{py} scripts/probe.py"\nmin_samples = 2\n'
        '[evals.metrics]\n'
        'quality = { direction = "higher", tolerance = 0.2 }\n'
        'turns = { direction = "lower", tolerance = 1.0 }\n'
        '[[evals]]\nname = "gpu-probe"\ncommand = "echo noop"\ngpu = true\n'
        '[[evals]]\nname = "silent-probe"\ncommand = "echo no file written"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Untracked file must NOT block --baseline (E4)
    (repo / "untracked.txt").write_text("ok", encoding="utf-8")
    rc = cli_main(["--project", str(repo), "eval", "--suite", "fast-probe", "--baseline", "--label", "init"])
    assert rc == 0
    base = load_baseline(repo / ".harness", "fast-probe")
    assert base is not None and base["metrics"] == {"quality": 8.0, "turns": 10.0}

    # Tracked modification MUST block --baseline (E4)
    (repo / "score.json").write_text(json.dumps({"quality": 9.0, "turns": 10.0}), encoding="utf-8")
    assert cli_main(["--project", str(repo), "eval", "--suite", "fast-probe", "--baseline"]) == 1

    # Commit improved score -> improved (exit 0)
    _git(repo, "add", "score.json")
    _git(repo, "commit", "-m", "improve")
    assert cli_main(["--project", str(repo), "eval", "--suite", "fast-probe"]) == 0
    assert "improved" in capsys.readouterr().out

    # Commit regressed score -> regressed (exit 1)
    (repo / "score.json").write_text(json.dumps({"quality": 7.0, "turns": 10.0}), encoding="utf-8")
    _git(repo, "add", "score.json")
    _git(repo, "commit", "-m", "regress")
    assert cli_main(["--project", str(repo), "eval", "--suite", "fast-probe"]) == 1
    assert "regressed" in capsys.readouterr().out

    # Stale output file is deleted before running (E5)
    cfg = load_config(repo)
    stale = repo / ".harness" / "runs" / "standalone" / "stale.json"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(json.dumps({"valid": True, "sample_size": 5, "metrics": {}}), encoding="utf-8")
    res_stale = run_eval(cfg, "silent-probe", out_path=stale)
    assert res_stale.verdict == "invalid-eval" and res_stale.exit_code == 1

    # GPU suite skipped when gpu_checks_enabled = false (D2)
    assert cli_main(["--project", str(repo), "eval", "--suite", "gpu-probe"]) == 0
    assert "skipped" in capsys.readouterr().out

    # Non-ancestor baseline commit -> not-comparable (exit 0) (D1)
    bp = baseline_path(repo / ".harness", "fast-probe")
    bp.write_text(json.dumps({"suite": "fast-probe", "commit": "0" * 40, "at": "now", "metrics": {"quality": 8.0}}), encoding="utf-8")
    assert cli_main(["--project", str(repo), "eval", "--suite", "fast-probe"]) == 0
    assert "not-comparable" in capsys.readouterr().out

    # Verify eval.end event contains all D14 fields
    events = [json.loads(line) for line in (repo / ".harness" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    eval_events = [e for e in events if e["kind"] == "eval.end"]
    assert eval_events
    required_keys = {"suite", "verdict", "metrics", "sample_size", "commit", "dirty", "baseline_commit", "duration_s", "task", "attempt", "label"}
    assert required_keys.issubset(eval_events[0].keys())
    assert eval_events[0]["label"] == "init"

    # doctor warns about unprotected scripts/probe.py (D19)
    assert cli_main(["--project", str(repo), "doctor"]) == 0
    doc_out = capsys.readouterr().out
    assert "unprotected eval script" in doc_out and "scripts/probe.py" in doc_out
