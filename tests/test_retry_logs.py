"""Tests for preserving untruncated failure logs and linking their paths in retry prompts."""

from __future__ import annotations

from pathlib import Path
import sys

from harness.config import CheckSpec, load_config
from harness.git_ops import git
from harness.loop import CheckResult, _save_checks_log, run_project_checks, run_task
from harness.tasks import create_task


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-m", "init")
    return path


def _write_config(
    repo: Path,
    builder: Path,
    reviewer: Path,
    *,
    check_cmd: str,
    build_max_attempts: int = 3,
) -> None:
    py = sys.executable.replace("\\", "/")
    b = str(builder).replace("\\", "/")
    r = str(reviewer).replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "retry-log-demo"
focus_branch = "main"
worktree_dir = "../retry-worktrees"

[loop]
concurrency = 1
build_max_attempts = {build_max_attempts}

[review]
max_rounds = 3
require_different = true

[runners.mock_build]
kind = "shell"
command = "{py}"
args = ["{b}", "{{prompt_file}}"]

[runners.mock_review]
kind = "shell"
command = "{py}"
args = ["{r}", "{{prompt_file}}"]

[tiers.build]
runner = "mock_build"
model = "builder-v1"

[tiers.review]
runner = "mock_review"
model = "reviewer-v1"

[[checks]]
name = "verify"
command = '{check_cmd}'
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: add harness.toml")


def _write_pass_reviewer(tmp_path: Path) -> Path:
    reviewer = tmp_path / "pass_reviewer.py"
    reviewer.write_text('print("VERDICT: PASS")\n', encoding="utf-8")
    return reviewer


def test_run_project_checks_preserves_full_output_and_saves_untruncated_log(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder = tmp_path / "noop_builder.py"
    builder.write_text("print('ok')\n", encoding="utf-8")
    reviewer = _write_pass_reviewer(tmp_path)
    py = sys.executable.replace("\\", "/")
    noisy_script = tmp_path / "noisy_check.py"
    noisy_script.write_text(
        """
import sys
print("HEAD_MARKER")
print("a" * 6000)
print("MIDDLE_MARKER_UNTRUNCATED_12345")
print("b" * 6000)
print("TAIL_MARKER")
sys.exit(1)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _write_config(repo, builder, reviewer, check_cmd=f'{py} -B "{str(noisy_script).replace(chr(92), "/")}"')
    cfg = load_config(repo)

    ok, results = run_project_checks(cfg, repo)
    assert ok is False
    assert len(results) == 1
    res = results[0]
    assert "HEAD_MARKER" in res.output
    assert "TAIL_MARKER" in res.output
    assert "omitted" in res.output
    assert "MIDDLE_MARKER_UNTRUNCATED_12345" not in res.output
    assert "MIDDLE_MARKER_UNTRUNCATED_12345" in res.full_output
    assert len(res.full_output) > 12000

    checks_log = _save_checks_log(cfg, "T-001", 1, results)
    assert checks_log.name == "checks-01.log"
    assert "MIDDLE_MARKER_UNTRUNCATED_12345" in checks_log.read_text(encoding="utf-8")

    # Suffix writes a separate file and fallback uses output when full_output is omitted
    legacy = CheckResult("legacy", False, "LEGACY_SHORT_OUTPUT", 0.2)
    rebase_log = _save_checks_log(cfg, "T-001", 1, [legacy], suffix="rebase")
    assert rebase_log.name == "checks-01-rebase.log"
    assert "LEGACY_SHORT_OUTPUT" in rebase_log.read_text(encoding="utf-8")
    assert "MIDDLE_MARKER_UNTRUNCATED_12345" in checks_log.read_text(encoding="utf-8")

    # Timeout populates both output and full_output with the timeout message
    timeout_cfg = type(cfg)(
        **{
            **cfg.__dict__,
            "checks": (CheckSpec("slow", f'"{sys.executable}" -c "import time; time.sleep(5)"', timeout_s=1),),
        }
    )
    ok_t, res_t = run_project_checks(timeout_cfg, repo)
    assert ok_t is False
    assert res_t[0].output == "Timed out after 1s"
    assert res_t[0].full_output == "Timed out after 1s"


def test_check_failure_retry_links_untruncated_checks_log_and_keeps_worktree_clean(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()

    check_script = tmp_path / "check_app.py"
    check_script.write_text(
        """
import sys
sys.path.insert(0, ".")
import app

if app.VALUE != 42:
    print("CHECK_HEAD_ERR")
    print("x" * 6000)
    print("MIDDLE_ROOT_CAUSE_9911: expected VALUE=42")
    print("y" * 6000)
    print("CHECK_TAIL_SUMMARY")
    sys.exit(1)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    builder = tmp_path / "check_retry_builder.py"
    builder.write_text(
        f"""
import subprocess, sys
from pathlib import Path

prompts_dir = Path({str(prompts_dir)!r})
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
attempt = len(list(prompts_dir.glob("prompt-*.txt"))) + 1
(prompts_dir / f"prompt-{{attempt}}.txt").write_text(prompt, encoding="utf-8")

# Record worktree cleanliness before builder modifies anything
dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
(prompts_dir / f"status-{{attempt}}.txt").write_text(dirty or "CLEAN", encoding="utf-8")

val = 2 if attempt == 1 else 42
Path("app.py").write_text(f"VALUE = {{val}}\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "-m", f"feat: set value {{val}}"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    py = sys.executable.replace("\\", "/")
    _write_config(repo, builder, _write_pass_reviewer(tmp_path), check_cmd=f'{py} -B "{str(check_script).replace(chr(92), "/")}"')
    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Fix failing noisy check")

    st = run_task(cfg, task)
    assert st.status == "done"
    assert st.attempts == 2
    assert (prompts_dir / "status-1.txt").read_text(encoding="utf-8") == "CLEAN"
    assert (prompts_dir / "status-2.txt").read_text(encoding="utf-8") == "CLEAN"

    checks_log = (cfg.state_path / "runs" / task.id / "checks-01.log").resolve()
    assert checks_log.is_file()
    log_text = checks_log.read_text(encoding="utf-8")
    assert "MIDDLE_ROOT_CAUSE_9911: expected VALUE=42" in log_text

    retry_prompt = (prompts_dir / "prompt-2.txt").read_text(encoding="utf-8")
    assert "CHECK_HEAD_ERR" in retry_prompt
    assert "CHECK_TAIL_SUMMARY" in retry_prompt
    assert "omitted" in retry_prompt
    assert "MIDDLE_ROOT_CAUSE_9911" not in retry_prompt
    assert str(checks_log) in retry_prompt


def test_build_nonzero_exit_retry_links_build_log_and_keeps_worktree_clean(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()

    builder = tmp_path / "failing_once_builder.py"
    builder.write_text(
        f"""
import subprocess, sys
from pathlib import Path

prompts_dir = Path({str(prompts_dir)!r})
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
attempt = len(list(prompts_dir.glob("prompt-*.txt"))) + 1
(prompts_dir / f"prompt-{{attempt}}.txt").write_text(prompt, encoding="utf-8")

dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
(prompts_dir / f"status-{{attempt}}.txt").write_text(dirty or "CLEAN", encoding="utf-8")

if attempt == 1:
    print("BUILD_EARLY_CAUSE_5511\\n" + ("z" * 3000) + "\\nBUILD_TAIL_ERR", file=sys.stderr)
    sys.exit(2)

Path("app.py").write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "-m", "feat: set value 42"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    py = sys.executable.replace("\\", "/")
    _write_config(
        repo,
        builder,
        _write_pass_reviewer(tmp_path),
        check_cmd=f'{py} -B -c "import app; assert app.VALUE == 42"',
    )
    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Recover from builder exit")

    st = run_task(cfg, task)
    assert st.status == "done"
    assert st.attempts == 2
    assert (prompts_dir / "status-1.txt").read_text(encoding="utf-8") == "CLEAN"
    assert (prompts_dir / "status-2.txt").read_text(encoding="utf-8") == "CLEAN"

    build_log = (cfg.state_path / "runs" / task.id / "build-01.log").resolve()
    assert build_log.is_file()
    assert "BUILD_EARLY_CAUSE_5511" in build_log.read_text(encoding="utf-8")

    retry_prompt = (prompts_dir / "prompt-2.txt").read_text(encoding="utf-8")
    assert "Build agent exited 2:" in retry_prompt
    assert "BUILD_TAIL_ERR" in retry_prompt
    assert "BUILD_EARLY_CAUSE_5511" not in retry_prompt
    assert str(build_log) in retry_prompt


def test_review_fix_retry_preserves_header_and_links_review_log(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()

    builder = tmp_path / "review_retry_builder.py"
    builder.write_text(
        f"""
import subprocess, sys
from pathlib import Path

prompts_dir = Path({str(prompts_dir)!r})
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
attempt = len(list(prompts_dir.glob("prompt-*.txt"))) + 1
(prompts_dir / f"prompt-{{attempt}}.txt").write_text(prompt, encoding="utf-8")

dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
(prompts_dir / f"status-{{attempt}}.txt").write_text(dirty or "CLEAN", encoding="utf-8")

val = 2 if "Review round 1 findings:" not in prompt else 42
Path("app.py").write_text(f"VALUE = {{val}}\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "-m", f"feat: set value {{val}}"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    reviewer = tmp_path / "verbose_fix_reviewer.py"
    reviewer.write_text(
        """
import sys
from pathlib import Path

prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
if "Review round 1" in prompt:
    print("VERDICT: FIX")
    print("- [bug] app.py:1 REVIEW_EARLY_FINDING_3344 " + ("r" * 3500))
    print("- [criteria] app.py:1 use VALUE = 42")
else:
    print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    py = sys.executable.replace("\\", "/")
    _write_config(repo, builder, reviewer, check_cmd=f'{py} -B -c "import app; assert app.VALUE >= 1"')
    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Address verbose review findings")

    st = run_task(cfg, task)
    assert st.status == "done"
    assert st.review_rounds == 2
    assert (prompts_dir / "status-1.txt").read_text(encoding="utf-8") == "CLEAN"
    assert (prompts_dir / "status-2.txt").read_text(encoding="utf-8") == "CLEAN"

    review_log = (cfg.state_path / "runs" / task.id / "review-01.log").resolve()
    assert review_log.is_file()
    assert "REVIEW_EARLY_FINDING_3344" in review_log.read_text(encoding="utf-8")

    retry_prompt = (prompts_dir / "prompt-2.txt").read_text(encoding="utf-8")
    assert "Review round 1 findings:\n" in retry_prompt
    assert "REVIEW_EARLY_FINDING_3344" not in retry_prompt
    assert str(review_log) in retry_prompt


def test_post_rebase_check_failure_saves_rebase_log_and_links_it_on_retry(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "limit.py").write_text("MAX_VALUE = 100\n", encoding="utf-8")
    git(repo, "add", "limit.py")
    git(repo, "commit", "-m", "feat: add limit")

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()

    check_script = tmp_path / "check_limit.py"
    check_script.write_text(
        """
import sys
sys.path.insert(0, ".")
import app, limit

if app.VALUE > limit.MAX_VALUE:
    print("REBASE_HEAD_ERR")
    print("m" * 6000)
    print("REBASE_MIDDLE_MARKER_7722")
    print("n" * 6000)
    print("REBASE_TAIL_ERR")
    sys.exit(1)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    builder = tmp_path / "rebase_retry_builder.py"
    builder.write_text(
        f"""
import subprocess, sys
from pathlib import Path

prompts_dir = Path({str(prompts_dir)!r})
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
attempt = len(list(prompts_dir.glob("prompt-*.txt"))) + 1
(prompts_dir / f"prompt-{{attempt}}.txt").write_text(prompt, encoding="utf-8")

dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
(prompts_dir / f"status-{{attempt}}.txt").write_text(dirty or "CLEAN", encoding="utf-8")

val = 42 if attempt == 1 else 5
Path("app.py").write_text(f"VALUE = {{val}}\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "-m", f"feat: set value {{val}}"], check=True)

main_repo = Path({str(repo)!r})
lim = main_repo / "limit.py"
if "MAX_VALUE = 100" in lim.read_text(encoding="utf-8"):
    lim.write_text("MAX_VALUE = 10\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main_repo), "add", "limit.py"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "commit", "-m", "feat: lower limit to 10"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    py = sys.executable.replace("\\", "/")
    _write_config(
        repo,
        builder,
        _write_pass_reviewer(tmp_path),
        check_cmd=f'{py} -B "{str(check_script).replace(chr(92), "/")}"',
        build_max_attempts=2,
    )
    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Recover from post-rebase check failure")

    st = run_task(cfg, task)
    assert st.status == "done"
    assert st.attempts == 2
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 5"
    assert (prompts_dir / "status-1.txt").read_text(encoding="utf-8") == "CLEAN"
    assert (prompts_dir / "status-2.txt").read_text(encoding="utf-8") == "CLEAN"

    rebase_log = (cfg.state_path / "runs" / task.id / "checks-01-rebase.log").resolve()
    assert rebase_log.is_file()
    assert "REBASE_MIDDLE_MARKER_7722" in rebase_log.read_text(encoding="utf-8")

    retry_prompt = (prompts_dir / "prompt-2.txt").read_text(encoding="utf-8")
    assert "Post-rebase check(s)" in retry_prompt
    assert "REBASE_MIDDLE_MARKER_7722" not in retry_prompt
    assert str(rebase_log) in retry_prompt
