"""Tests for the 3 Phase-2 pieces: ## Eval Plan, post-merge eval --task, and cross-repo/self-eval."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from harness.cli import main as cli_main
from harness.config import load_config
from harness.eval_gate import eval_task_commit
from harness.ledger import SHARED_LEDGER_ENV, append_shared_entry, append_shared_reflection, render_shared_summary
from harness.tasks import Task, TaskState, extract_eval_hypothesis, save_state, task_digest, validate_task_template


def test_eval_plan_validation_and_digest_compat_pure() -> None:
    base_body = (
        "## Summary\n- Do x.\n\n## Source\n- Issue #1.\n\n## Done when\n- [ ] Works.\n\n"
        "## Out of scope\n- Nothing else.\n\n## Files to read\n- `a.py`\n"
    )
    t_plain = Task(id="T-001", title="Fix bug", body=base_body)
    # Digest unchanged when eval is empty (C13); existing tickets pass when require_eval_plan=False (C14)
    d1 = task_digest(t_plain)
    assert validate_task_template(t_plain, require_eval_plan=False, valid_eval_suites=("fast",)) == []
    assert any("[eval]" in i for i in validate_task_template(t_plain, require_eval_plan=True, valid_eval_suites=("fast",)))

    # Unknown eval suite rejected even when require_eval_plan=False
    t_bad_suite = Task(id="T-001", title="Fix bug", eval="nonexistent", body=base_body)
    assert any("Unknown eval suite" in i for i in validate_task_template(t_bad_suite, valid_eval_suites=("fast",)))

    # Filled ## Eval Plan passes and extracts Hypothesis cleanly
    eval_body = base_body + "\n## Eval Plan\n- Hypothesis: Cuts latency by 15%.\n- Measure: `fast`\n"
    t_ok = Task(id="T-001", title="Fix bug", eval="fast", body=eval_body)
    assert task_digest(t_ok) != d1
    assert validate_task_template(t_ok, require_eval_plan=True, valid_eval_suites=("fast",)) == []
    assert extract_eval_hypothesis(t_ok.body) == "Cuts latency by 15%."


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_post_merge_eval_task_commit_e2e(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")

    (repo / "probe.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "val = float(Path('val.txt').read_text(encoding='utf-8').strip())\n"
        "Path(os.environ['HARNESS_EVAL_OUT']).write_text(json.dumps("
        "{'schema': 1, 'suite': 'p', 'valid': True, 'sample_size': 1, 'metrics': {'q': val}}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (repo / "val.txt").write_text("5.0\n", encoding="utf-8")
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        f'[project]\nname = "demo"\nfocus_branch = "main"\nworktree_dir = "{(tmp_path / "wt").as_posix()}"\n'
        f'[[evals]]\nname = "p"\ncommand = "{py} probe.py"\n'
        '[evals.metrics]\nq = { direction = "higher", tolerance = 0.2 }\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "parent")

    # Landed commit for T-001 improves q from 5.0 -> 7.0
    (repo / "val.txt").write_text("7.0\n", encoding="utf-8")
    _git(repo, "add", "val.txt")
    _git(repo, "commit", "-m", "T-001 improve")
    t1_sha = _git(repo, "rev-parse", "HEAD")

    # A later unrelated commit drops q to 3.0 on HEAD — T-001 eval must still isolate T-001 vs its parent!
    (repo / "val.txt").write_text("3.0\n", encoding="utf-8")
    _git(repo, "add", "val.txt")
    _git(repo, "commit", "-m", "later unrelated regression")

    cfg = load_config(repo)
    save_state(cfg.state_path, TaskState(id="T-001", status="done", landed_commit=t1_sha))

    res = eval_task_commit(cfg, "T-001", "p", label="post-merge")
    assert res.verdict == "improved" and res.metrics == {"q": 7.0} and res.commit == t1_sha
    assert cli_main(["--project", str(repo), "eval", "--suite", "p", "--task", "T-001"]) == 0
    assert "improved" in capsys.readouterr().out


def test_cross_repo_shared_ledger_zero_prose(tmp_path: Path, monkeypatch) -> None:
    shared = tmp_path / "shared_ledger.jsonl"
    monkeypatch.setenv(SHARED_LEDGER_ENV, str(shared))

    assert append_shared_entry("secret-game-project", verdict="regressed", process={"build_attempts": 2, "review_rounds": 3, "wall_s": 40.0, "builder": "claude:opus", "reviewer": "claude:sonnet"}, needs_reflection=True)
    assert append_shared_entry("public-tool", verdict="neutral", process={"build_attempts": 1, "review_rounds": 1, "wall_s": 12.0, "builder": "claude:opus", "reviewer": "claude:sonnet"}, needs_reflection=False)
    assert append_shared_reflection("secret-game-project", problem_key="harness/diff-trunc", model="claude:sonnet")
    assert append_shared_reflection("public-tool", problem_key="harness/diff-trunc", model="claude:sonnet")

    raw = shared.read_text(encoding="utf-8")
    assert "secret-game-project" not in raw and "public-tool" not in raw
    summary = render_shared_summary(shared)
    assert "Merged runs: 2 across 2 repo(s)" in summary
    assert "`harness/diff-trunc` (hits: 2, repos: 2)" in summary
