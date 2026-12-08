"""Tests for exposing repo [[checks]] and inline [[evals]] commands in _build_prompt."""

from __future__ import annotations

from pathlib import Path
import sys

from harness.config import CheckSpec, EvalSpec, HarnessConfig, MetricSpec, load_config
from harness.git_ops import git
from harness.loop import _build_prompt, run_task
from harness.tasks import Task, create_task


def test_build_prompt_lists_repo_check_commands_and_cwd(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        root=tmp_path,
        project_name="demo",
        checks=(
            CheckSpec(name="unit", command="python -m pytest -q"),
            CheckSpec(name="lint", command="ruff check .", cwd="pkg"),
        ),
    )
    prompt = _build_prompt(cfg, Task(id="T-001", title="Demo"))
    assert "- Automated checks that must pass: unit, lint.\n" in prompt
    assert "  - unit: python -m pytest -q\n" in prompt
    assert "  - lint (cwd=pkg): ruff check .\n" in prompt
    assert "(cwd=.)" not in prompt
    assert "task-check" not in prompt

    empty = _build_prompt(HarnessConfig(root=tmp_path, project_name="demo"), Task(id="T-002", title="Empty"))
    assert "- Automated checks that must pass: (none).\n" in empty


def test_build_prompt_filters_gpu_checks_and_coexists_with_task_checks(tmp_path: Path) -> None:
    checks = (
        CheckSpec(name="unit", command="pytest -q"),
        CheckSpec(name="gpu-bench", command="python bench.py --gpu", gpu=True),
    )
    task = Task(id="T-001", title="Demo", checks=["pytest -q tests/a.py", 'python -c "print(1, 2)"'])

    no_gpu = _build_prompt(HarnessConfig(root=tmp_path, project_name="demo", checks=checks, gpu_checks_enabled=False), task)
    assert "- Automated checks that must pass: unit, task-check-1, task-check-2.\n" in no_gpu
    assert "  - unit: pytest -q\n" in no_gpu
    assert "  - task-check-1: pytest -q tests/a.py\n" in no_gpu
    assert '  - task-check-2: python -c "print(1, 2)"\n' in no_gpu
    assert no_gpu.index("  - unit: pytest -q") < no_gpu.index("  - task-check-1:")
    assert "gpu-bench" not in no_gpu
    assert "python bench.py --gpu" not in no_gpu

    with_gpu = _build_prompt(HarnessConfig(root=tmp_path, project_name="demo", checks=checks, gpu_checks_enabled=True), task)
    assert "- Automated checks that must pass: unit, gpu-bench, task-check-1, task-check-2.\n" in with_gpu
    assert "  - gpu-bench: python bench.py --gpu\n" in with_gpu
    assert with_gpu.index("  - gpu-bench:") < with_gpu.index("  - task-check-1:")


def test_build_prompt_includes_inline_eval_gate_when_enabled(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        root=tmp_path,
        project_name="demo",
        eval_enabled=True,
        evals=(
            EvalSpec(name="offline", command="python offline.py", inline=False),
            EvalSpec(
                name="self-probe",
                command="python -B tools/self_eval.py",
                inline=True,
                metrics={
                    "total_py_loc": MetricSpec("lower", 250.0),
                    "pass_rate": MetricSpec("higher", 0.05),
                    "external_deps": MetricSpec("lower", 0.0),
                },
            ),
        ),
    )
    prompt = _build_prompt(cfg, Task(id="T-001", title="Demo"))
    eval_lines = [line for line in prompt.splitlines() if "Inline eval gate" in line]
    assert len(eval_lines) == 1
    line = eval_lines[0]
    assert "`self-probe`" in line
    assert "`python -B tools/self_eval.py`" in line
    assert "$HARNESS_EVAL_OUT" in line
    assert "total_py_loc lower±250" in line
    assert "pass_rate higher±0.05" in line
    assert "external_deps lower±0" in line
    assert "(cwd=" not in line
    assert "offline" not in prompt

    cwd_cfg = HarnessConfig(
        root=tmp_path,
        project_name="demo",
        eval_enabled=True,
        evals=(EvalSpec(name="perf", command="python bench.py", cwd="bench", inline=True),),
    )
    cwd_prompt = _build_prompt(cwd_cfg, Task(id="T-002", title="Bench"))
    cwd_lines = [line for line in cwd_prompt.splitlines() if "Inline eval gate" in line]
    assert len(cwd_lines) == 1
    assert "`perf` (cwd=bench): `python bench.py`" in cwd_lines[0]
    assert "$HARNESS_EVAL_OUT" in cwd_lines[0]
    assert "metrics:" not in cwd_lines[0]


def test_build_prompt_omits_inline_eval_when_disabled_missing_or_gpu_filtered(tmp_path: Path) -> None:
    inline_ev = EvalSpec(
        name="self-probe",
        command="python -B tools/self_eval.py",
        inline=True,
        metrics={"total_py_loc": MetricSpec("lower", 250.0)},
    )
    gpu_ev = EvalSpec(
        name="gpu-probe",
        command="python gpu_eval.py",
        gpu=True,
        inline=True,
        metrics={"fps": MetricSpec("higher", 1.5)},
    )
    task = Task(id="T-001", title="Demo")

    disabled = _build_prompt(HarnessConfig(root=tmp_path, project_name="demo", eval_enabled=False, evals=(inline_ev,)), task)
    assert "Inline eval gate" not in disabled
    assert "tools/self_eval.py" not in disabled

    no_inline = _build_prompt(
        HarnessConfig(
            root=tmp_path,
            project_name="demo",
            eval_enabled=True,
            evals=(EvalSpec(name="manual", command="python manual.py", inline=False),),
        ),
        task,
    )
    assert "Inline eval gate" not in no_inline
    assert "manual.py" not in no_inline

    gpu_off = _build_prompt(
        HarnessConfig(root=tmp_path, project_name="demo", eval_enabled=True, gpu_checks_enabled=False, evals=(gpu_ev,)),
        task,
    )
    assert "Inline eval gate" not in gpu_off
    assert "gpu_eval.py" not in gpu_off

    gpu_on = _build_prompt(
        HarnessConfig(root=tmp_path, project_name="demo", eval_enabled=True, gpu_checks_enabled=True, evals=(gpu_ev,)),
        task,
    )
    assert "Inline eval gate `gpu-probe`: `python gpu_eval.py`" in gpu_on
    assert "fps higher±1.5" in gpu_on


def test_run_task_builder_receives_exact_check_and_inline_eval_commands(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    captured_prompt = tmp_path / "captured_prompt.txt"
    builder = tmp_path / "mock_builder.py"
    builder.write_text(
        f"""
from pathlib import Path
import subprocess, sys

Path({str(captured_prompt)!r}).write_text(Path(sys.argv[1]).read_text(encoding="utf-8"), encoding="utf-8")
Path("app.py").write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "-m", "feat: set VALUE=42"], check=True)
print("built ok")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    eval_script = tmp_path / "mock_eval.py"
    eval_script.write_text(
        """
import json, os
from pathlib import Path

Path(os.environ["HARNESS_EVAL_OUT"]).write_text(
    json.dumps({"valid": True, "sample_size": 1, "metrics": {"loc": 1.0}}),
    encoding="utf-8",
)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    py = sys.executable.replace("\\", "/")
    b_path = str(builder).replace("\\", "/")
    e_path = str(eval_script).replace("\\", "/")
    check_cmd = f'{py} -B -c "import app; assert app.VALUE == 42"'
    eval_cmd = f"{py} -B {e_path}"

    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-worktrees"

[eval]
enabled = true

[runners.mock_build]
kind = "shell"
command = "{py}"
args = ["{b_path}", "{{prompt_file}}"]

[tiers.build]
runner = "mock_build"
model = "builder-v1"

[[checks]]
name = "unit-smoke"
command = '{check_cmd}'

[[evals]]
name = "size-probe"
inline = true
command = '{eval_cmd}'

[evals.metrics]
loc = {{ direction = "lower", tolerance = 10.0 }}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "init")

    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Set VALUE to 42")
    st = run_task(cfg, task)
    assert st.status == "done"

    prompt = captured_prompt.read_text(encoding="utf-8")
    assert "- Automated checks that must pass: unit-smoke.\n" in prompt
    assert f"  - unit-smoke: {check_cmd}\n" in prompt
    assert f"- Inline eval gate `size-probe`: `{eval_cmd}`" in prompt
    assert "$HARNESS_EVAL_OUT" in prompt
    assert "loc lower±10" in prompt
