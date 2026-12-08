"""Unit and end-to-end tests for the outer-loop runtime meter in build and review prompts."""

from __future__ import annotations

from pathlib import Path
import re
import sys

from harness.config import CheckSpec, HarnessConfig, load_config
from harness.git_ops import ensure_worktree, git
from harness.loop import _build_prompt, _review_prompt, land_task, run_task
from harness.tasks import Task, create_task


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.com")
    (path / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-m", "init")
    return path


def test_build_prompt_default_and_attempt_one(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        root=tmp_path,
        project_name="demo",
        build_max_attempts=3,
        review_max_rounds=2,
        agent_timeout_s=900,
        checks=(CheckSpec(name="unit", command="pytest -q"),),
    )
    task = Task(id="T-001", title="Demo", body="Implement feature.")

    prompt = _build_prompt(cfg, task)
    lines = prompt.splitlines()
    assert lines[0] == "You are working on task T-001: Demo"
    assert lines[1] == "Project: demo (read AGENTS.md first)."
    assert lines[2] == (
        "Runtime meter: build attempt 1 (failure budget 1/3)"
        " | review rounds 0/2 | step timeout 900s | prior elapsed 0s"
    )
    assert "FINAL attempt" not in lines[2]
    assert "Automated checks that must pass: unit." in prompt


def test_build_prompt_retries_and_final_warning(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        root=tmp_path,
        project_name="demo",
        build_max_attempts=3,
        review_max_rounds=3,
        agent_timeout_s=1800,
    )
    task = Task(id="T-002", title="Retry test", body="Fix bug.")

    retry = _build_prompt(cfg, task, attempt=2, build_failures=1, review_rounds=0, elapsed_s=17.6)
    assert (
        "Runtime meter: build attempt 2 (failure budget 2/3)"
        " | review rounds 0/3 | step timeout 1800s | prior elapsed 18s"
    ) in retry
    assert "FINAL attempt" not in retry

    after_review = _build_prompt(
        cfg,
        task,
        "Review round 1 findings:\n- [bug] app.py:1 fix value",
        attempt=2,
        build_failures=0,
        review_rounds=1,
        elapsed_s=42.2,
    )
    assert (
        "Runtime meter: build attempt 2 (failure budget 1/3)"
        " | review rounds 1/3 | step timeout 1800s | prior elapsed 42s"
    ) in after_review
    assert "Review round 1 findings:" in after_review
    assert "FINAL attempt" not in after_review

    final = _build_prompt(cfg, task, attempt=3, build_failures=2, review_rounds=1, elapsed_s=95.0)
    assert (
        "Runtime meter: build attempt 3 (failure budget 3/3)"
        " | review rounds 1/3 | step timeout 1800s | prior elapsed 95s"
        " — FINAL attempt before human escalation"
    ) in final

    single = HarnessConfig(root=tmp_path, project_name="demo", build_max_attempts=1, agent_timeout_s=300)
    single_prompt = _build_prompt(single, task, elapsed_s=-0.2)
    assert (
        "Runtime meter: build attempt 1 (failure budget 1/1)"
        " | review rounds 0/3 | step timeout 300s | prior elapsed 0s"
        " — FINAL attempt before human escalation"
    ) in single_prompt


def test_review_prompt_meter_variants() -> None:
    task = Task(id="T-003", title="Review test", body="Check diff.")

    default_prompt = _review_prompt(task, "+VALUE = 2\n", 1)
    default_lines = default_prompt.splitlines()
    assert default_lines[0] == "Review round 1 for task T-003: Review test"
    assert default_lines[1] == "You are read-only. Do NOT edit files or commit."
    assert "Runtime meter:" not in default_prompt

    no_max_with_timeout = _review_prompt(task, "+VALUE = 2\n", 1, timeout_s=600, elapsed_s=5.0)
    assert "Runtime meter:" not in no_max_with_timeout

    round1 = _review_prompt(task, "+VALUE = 2\n", 1, max_rounds=3, timeout_s=600, elapsed_s=12.4)
    r1_lines = round1.splitlines()
    assert r1_lines[0] == "Review round 1 for task T-003: Review test"
    assert r1_lines[1] == "Runtime meter: review round 1/3 | step timeout 600s | prior elapsed 12s"
    assert r1_lines[2] == "You are read-only. Do NOT edit files or commit."
    assert "FINAL round" not in r1_lines[1]

    no_timeout = _review_prompt(task, "+VALUE = 2\n", 2, max_rounds=3, timeout_s=None, elapsed_s=30.0)
    assert no_timeout.splitlines()[1] == "Runtime meter: review round 2/3 | prior elapsed 30s"
    assert "step timeout" not in no_timeout

    final_with_timeout = _review_prompt(task, "+VALUE = 2\n", 3, max_rounds=3, timeout_s=600, elapsed_s=88.9)
    assert final_with_timeout.splitlines()[1] == (
        "Runtime meter: review round 3/3 | step timeout 600s | prior elapsed 89s"
        " — FINAL round before human escalation"
    )

    final_no_timeout = _review_prompt(task, "+VALUE = 2\n", 2, max_rounds=2, timeout_s=None, elapsed_s=10.0)
    assert final_no_timeout.splitlines()[1] == (
        "Runtime meter: review round 2/2 | prior elapsed 10s"
        " — FINAL round before human escalation"
    )


def _write_meter_harness_toml(repo: Path, builder: Path, reviewer: Path, *, timeout_s: int = 777) -> None:
    py = sys.executable.replace("\\", "/")
    b = str(builder).replace("\\", "/")
    r = str(reviewer).replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "meter-demo"
focus_branch = "main"
worktree_dir = "../meter-worktrees"

[loop]
concurrency = 1
build_max_attempts = 2
agent_timeout_s = {timeout_s}

[review]
max_rounds = 2
require_different = true
require_ticket_review = false

[runners.mock_b]
kind = "shell"
command = "{py}"
args = ["{b}", "{{prompt_file}}"]

[runners.mock_r]
kind = "shell"
command = "{py}"
args = ["{r}", "{{prompt_file}}"]

[tiers.build]
runner = "mock_b"
model = "b-1"

[tiers.review]
runner = "mock_r"
model = "r-1"

[[checks]]
name = "unit"
command = "{py} -B -c \\"import app; assert app.VALUE >= 2\\""
""".strip()
        + "\n",
        encoding="utf-8",
    )


def test_run_task_runtime_meter_across_build_retries_and_review_rounds(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    capture_dir = tmp_path / "captured"
    capture_dir.mkdir()
    cap = str(capture_dir).replace("\\", "/")

    builder = tmp_path / "mock_builder.py"
    builder.write_text(
        f"""
from pathlib import Path
import subprocess, sys

cap = Path("{cap}")
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
idx = len(list(cap.glob("build-*.txt"))) + 1
(cap / f"build-{{idx}}.txt").write_text(prompt, encoding="utf-8")

if idx == 1:
    Path("app.py").write_text("VALUE = 0\\n", encoding="utf-8")
elif idx == 2:
    Path("app.py").write_text("VALUE = 2\\n", encoding="utf-8")
else:
    Path("app.py").write_text("VALUE = 42\\n", encoding="utf-8")

subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-m", f"feat: build attempt {{idx}}"], check=True)
print("built")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    reviewer = tmp_path / "mock_reviewer.py"
    reviewer.write_text(
        f"""
from pathlib import Path
import sys

cap = Path("{cap}")
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
idx = len(list(cap.glob("review-*.txt"))) + 1
(cap / f"review-{{idx}}.txt").write_text(prompt, encoding="utf-8")

if idx == 1:
    print("VERDICT: FIX\\n- [criteria] app.py:1 set VALUE = 42")
else:
    print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    _write_meter_harness_toml(repo, builder, reviewer, timeout_s=777)
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: add harness config")

    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Set value to 42")
    st = run_task(cfg, task)
    assert st.status == "done"

    b1 = (capture_dir / "build-1.txt").read_text(encoding="utf-8")
    b2 = (capture_dir / "build-2.txt").read_text(encoding="utf-8")
    b3 = (capture_dir / "build-3.txt").read_text(encoding="utf-8")
    r1 = (capture_dir / "review-1.txt").read_text(encoding="utf-8")
    r2 = (capture_dir / "review-2.txt").read_text(encoding="utf-8")

    assert re.search(
        r"^Runtime meter: build attempt 1 \(failure budget 1/2\) \| review rounds 0/2"
        r" \| step timeout 777s \| prior elapsed \d+s$",
        b1,
        re.M,
    )
    assert "FINAL attempt" not in b1

    assert re.search(
        r"^Runtime meter: build attempt 2 \(failure budget 2/2\) \| review rounds 0/2"
        r" \| step timeout 777s \| prior elapsed \d+s — FINAL attempt before human escalation$",
        b2,
        re.M,
    )

    assert re.search(
        r"^Runtime meter: review round 1/2 \| step timeout 777s \| prior elapsed \d+s$",
        r1,
        re.M,
    )
    assert "FINAL round" not in r1

    assert re.search(
        r"^Runtime meter: build attempt 3 \(failure budget 2/2\) \| review rounds 1/2"
        r" \| step timeout 777s \| prior elapsed \d+s — FINAL attempt before human escalation$",
        b3,
        re.M,
    )
    assert "Review round 1 findings:" in b3

    assert re.search(
        r"^Runtime meter: review round 2/2 \| step timeout 777s \| prior elapsed \d+s"
        r" — FINAL round before human escalation$",
        r2,
        re.M,
    )


def test_land_task_passes_runtime_meter_to_reviewer(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    capture = tmp_path / "land_review.txt"
    cap = str(capture).replace("\\", "/")

    builder = tmp_path / "unused_builder.py"
    builder.write_text("print('unused')\n", encoding="utf-8")
    reviewer = tmp_path / "land_reviewer.py"
    reviewer.write_text(
        f"""
from pathlib import Path
import sys

Path("{cap}").write_text(Path(sys.argv[1]).read_text(encoding="utf-8"), encoding="utf-8")
print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    _write_meter_harness_toml(repo, builder, reviewer, timeout_s=555)
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: add harness config")

    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Prebuilt change")
    wt, _branch = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, task.id, cfg.focus_branch)
    (wt / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    git(wt, "add", "app.py")
    git(wt, "commit", "-m", "feat: prebuilt value")

    st = land_task(cfg, task)
    assert st.status == "done"

    rev_prompt = capture.read_text(encoding="utf-8")
    assert re.search(
        r"^Runtime meter: review round 1/2 \| step timeout 555s \| prior elapsed \d+s$",
        rev_prompt,
        re.M,
    )
    assert "FINAL round" not in rev_prompt
