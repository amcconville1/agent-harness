"""Tests for opt-in automated PR lifecycle (`[pr]` config, `pr_ops.py`, loop, CLI approve & doctor)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from harness import cli
from harness.config import ConfigError, load_config
from harness.eval_gate import load_baseline, save_baseline
from harness.git_ops import git, sync_focus_branch
from harness.loop import approve_task, run_task
from harness.tasks import create_task, load_state


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir(parents=True, exist_ok=True)
    git(bare, "init", "--bare", "-b", "main")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "init")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-u", "origin", "main")
    return repo, bare


def _write_mock_scripts(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    builder = tmp_path / "mock_builder.py"
    builder.write_text(
        """
import os, subprocess, sys
from pathlib import Path

mode = os.environ.get("MOCK_BUILD_MODE", "ok")
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
target = Path("protected_cfg.md") if mode == "protected" else Path("app.py")
if mode == "fix_after_review" and "Review round 1 findings" not in prompt:
    target.write_text("VALUE = 2\\n", encoding="utf-8")
else:
    target.write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], check=True)
st = subprocess.run(["git", "diff", "--cached", "--quiet"])
if st.returncode != 0:
    subprocess.run(["git", "commit", "-m", "feat: update value"], check=True)
else:
    subprocess.run(["git", "commit", "--allow-empty", "-m", "chore: polish"], check=True)
print("built ok")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    reviewer = tmp_path / "mock_reviewer.py"
    reviewer.write_text(
        """
import os, sys
from pathlib import Path

mode = os.environ.get("MOCK_REVIEW_MODE", "pass")
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
if mode == "fix_once" and "Review round 1" in prompt:
    print("VERDICT: FIX\\n- [bug] app.py:1 use VALUE = 42")
else:
    print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    gh_log = tmp_path / "gh_calls.jsonl"
    mock_gh = tmp_path / "mock_gh.py"
    mock_gh.write_text(
        f"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(gh_log)!r})
body_text = ""
if "--body-file" in args:
    idx = args.index("--body-file")
    body_text = Path(args[idx + 1]).read_text(encoding="utf-8")
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args, "body_len": len(body_text), "has_summary": "## Summary" in body_text}}) + "\\n")

if args[:2] == ["auth", "status"]:
    if os.environ.get("MOCK_GH_AUTH", "ok") == "ok":
        print("Logged in to github.com as demo-user")
        sys.exit(0)
    print("You are not logged into any GitHub hosts.", file=sys.stderr)
    sys.exit(1)

if args[:2] == ["pr", "create"]:
    num = os.environ.get("MOCK_GH_PR_NUM", "17")
    print(f"https://github.com/example/demo-app/pull/{{num}}")
    sys.exit(0)

if args[:2] in (["pr", "edit"], ["pr", "ready"], ["pr", "merge"]):
    print("ok")
    sys.exit(0)

print(f"unexpected gh args: {{args}}", file=sys.stderr)
sys.exit(2)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return builder, reviewer, mock_gh, gh_log


def _write_toml(
    repo: Path,
    builder: Path,
    reviewer: Path,
    mock_gh: Path,
    *,
    pr_enabled: bool = True,
    pr_draft: bool = True,
    pr_auto_merge: bool = True,
    pr_merge_method: str = "squash",
    pr_delete_branch: bool = True,
) -> None:
    py = sys.executable.replace("\\", "/")
    b = str(builder).replace("\\", "/")
    r = str(reviewer).replace("\\", "/")
    gh = str(mock_gh).replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo-app"
focus_branch = "main"
worktree_dir = "../demo-app-worktrees"

[protected]
paths = ["harness.toml", "protected_*.md"]

[loop]
concurrency = 2
build_max_attempts = 3

[review]
max_rounds = 3
require_different = true

[pr]
enabled = {"true" if pr_enabled else "false"}
command = "{gh}"
remote = "origin"
draft = {"true" if pr_draft else "false"}
auto_merge = {"true" if pr_auto_merge else "false"}
merge_method = "{pr_merge_method}"
delete_branch = {"true" if pr_delete_branch else "false"}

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
name = "python-syntax"
command = '{py} -B -c "import app; assert app.VALUE >= 1"'
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: add harness.toml")
    git(repo, "push", "origin", "main")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_pr_config_validation_and_doctor_auth_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _bare = _init_repo_with_origin(tmp_path)
    builder, reviewer, mock_gh, _log = _write_mock_scripts(tmp_path)
    _write_toml(repo, builder, reviewer, mock_gh, pr_merge_method="rebase")
    cfg = load_config(repo)
    assert cfg.pr_enabled is True
    assert cfg.pr_merge_method == "rebase"
    assert cfg.pr_draft is True
    assert cfg.pr_auto_merge is True
    assert cfg.pr_delete_branch is True

    monkeypatch.setenv("MOCK_GH_AUTH", "ok")
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    assert "OK (authenticated)" in capsys.readouterr().out

    monkeypatch.setenv("MOCK_GH_AUTH", "fail")
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    assert "not logged in" in capsys.readouterr().out

    # Invalid merge_method raises ConfigError
    toml = (repo / "harness.toml").read_text(encoding="utf-8").replace('merge_method = "rebase"', 'merge_method = "fast"')
    (repo / "harness.toml").write_text(toml, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(repo)


def test_pr_draft_update_ready_and_auto_merge_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, bare = _init_repo_with_origin(tmp_path)
    builder, reviewer, mock_gh, gh_log = _write_mock_scripts(tmp_path)
    _write_toml(repo, builder, reviewer, mock_gh, pr_enabled=True, pr_draft=True, pr_auto_merge=True)
    cfg = load_config(repo)

    monkeypatch.setenv("MOCK_BUILD_MODE", "fix_after_review")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "fix_once")
    monkeypatch.setenv("MOCK_GH_PR_NUM", "42")

    task = create_task(cfg.tasks_path, "Raise value via PR")
    st = run_task(cfg, task)

    assert st.status == "done"
    assert st.pr_url == "https://github.com/example/demo-app/pull/42"
    assert st.pr_number == "42"
    assert not (cfg.resolved_worktree_dir / task.id).exists()

    # Branch was pushed to bare origin
    assert f"task/{task.id}" in git(bare, "branch", "--list", f"task/{task.id}")

    # Verify exact gh call sequence: create --draft -> edit (round 2) -> edit (post-review) -> ready -> merge
    calls = _read_jsonl(gh_log)
    verbs = [c["args"][:2] for c in calls]
    assert verbs == [
        ["pr", "create"],
        ["pr", "edit"],
        ["pr", "edit"],
        ["pr", "ready"],
        ["pr", "merge"],
    ]
    assert "--draft" in calls[0]["args"]
    assert calls[0]["has_summary"] is True
    assert "--squash" in calls[-1]["args"]
    assert "--delete-branch" in calls[-1]["args"]

    # Verify telemetry events and updated summary file
    events = [e["kind"] for e in _read_jsonl(cfg.state_path / "events.jsonl")]
    for kind in ("pr.created", "pr.updated", "pr.ready", "pr.merged", "task.done"):
        assert kind in events
    summary_text = (cfg.summaries_path / f"{task.id}.md").read_text(encoding="utf-8")
    assert st.pr_url in summary_text
    assert "Status: `done`" in summary_text


def test_pr_protected_path_pauses_then_cli_approve_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = _init_repo_with_origin(tmp_path)
    builder, reviewer, mock_gh, gh_log = _write_mock_scripts(tmp_path)
    _write_toml(repo, builder, reviewer, mock_gh, pr_enabled=True, pr_draft=True, pr_auto_merge=True)
    cfg = load_config(repo)

    monkeypatch.setenv("MOCK_BUILD_MODE", "protected")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")
    monkeypatch.setenv("MOCK_GH_PR_NUM", "99")

    task = create_task(cfg.tasks_path, "Touch protected file via PR")
    st = run_task(cfg, task)

    assert st.status == "needs-human"
    assert st.pr_url == "https://github.com/example/demo-app/pull/99"
    assert st.pr_number == "99"
    assert st.pr_url in st.note
    assert "protected_cfg.md" in st.protected_paths

    # Merge has NOT been called yet
    calls_before = [c["args"][:2] for c in _read_jsonl(gh_log)]
    assert ["pr", "ready"] in calls_before
    assert ["pr", "merge"] not in calls_before

    # CLI approve merges the PR cleanly and removes worktree
    rc = cli.main(["--project", str(repo), "task", "approve", task.id])
    assert rc == 0
    st_done = load_state(cfg.state_path, task.id)
    assert st_done.status == "done"
    assert st_done.protected_paths == []
    assert not (cfg.resolved_worktree_dir / task.id).exists()
    calls_after = [c["args"][:2] for c in _read_jsonl(gh_log)]
    assert calls_after[-1] == ["pr", "merge"]
    events = [e["kind"] for e in _read_jsonl(cfg.state_path / "events.jsonl")]
    assert "pr.merged" in events and "task.done" in events


def test_pr_auto_merge_false_pauses_with_ready_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = _init_repo_with_origin(tmp_path)
    builder, reviewer, mock_gh, gh_log = _write_mock_scripts(tmp_path)
    _write_toml(repo, builder, reviewer, mock_gh, pr_enabled=True, pr_draft=True, pr_auto_merge=False)
    cfg = load_config(repo)

    monkeypatch.setenv("MOCK_BUILD_MODE", "ok")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")
    monkeypatch.setenv("MOCK_GH_PR_NUM", "105")

    task = create_task(cfg.tasks_path, "Manual merge PR")
    st = run_task(cfg, task)

    assert st.status == "needs-human"
    assert st.pr_url == "https://github.com/example/demo-app/pull/105"
    assert st.pr_url in st.note
    calls = [c["args"][:2] for c in _read_jsonl(gh_log)]
    assert ["pr", "create"] in calls
    assert ["pr", "ready"] in calls
    assert ["pr", "merge"] not in calls


def _on_gh_merge(mock_gh: Path, code: str) -> None:
    """Run extra code inside the mock `gh` when `pr merge` is called."""
    marker = 'if args[:2] == ["pr", "create"]:'
    src = mock_gh.read_text(encoding="utf-8")
    assert marker in src
    body = "".join(f"    {line}\n" for line in ["import subprocess", *code.strip().splitlines()])
    mock_gh.write_text(src.replace(marker, f'if args[:2] == ["pr", "merge"]:\n{body}\n{marker}'), encoding="utf-8")


def test_pr_merge_removes_worktree_before_gh_merge_and_restores_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = _init_repo_with_origin(tmp_path)
    builder, reviewer, mock_gh, _log = _write_mock_scripts(tmp_path)
    _write_toml(repo, builder, reviewer, mock_gh, pr_auto_merge=False)
    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Merge with branch deletion")
    wt = cfg.resolved_worktree_dir / task.id
    _on_gh_merge(
        mock_gh,
        f"""
if Path({str(wt)!r}).exists():
    sys.exit("worktree still exists at merge time")
if os.environ.get("MOCK_GH_MERGE") == "fail":
    sys.exit("merge blocked by branch rules")
subprocess.run(["git", "-C", {str(repo)!r}, "branch", "-D", "task/{task.id}"], check=True)
""",
    )
    assert run_task(cfg, task).status == "needs-human"
    task_sha = git(wt, "rev-parse", "HEAD")

    monkeypatch.setenv("MOCK_GH_MERGE", "fail")
    ok, st, err = approve_task(cfg, task.id)
    assert not ok and "merge blocked by branch rules" in err
    assert st.status == "needs-human"
    assert git(wt, "rev-parse", "HEAD") == task_sha
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == f"task/{task.id}"

    monkeypatch.delenv("MOCK_GH_MERGE")
    ok, st, err = approve_task(cfg, task.id)
    assert ok, err
    assert st.status == "done"
    assert not wt.exists()
    assert git(repo, "branch", "--list", f"task/{task.id}") == ""


def test_pr_sync_dirty_primary_does_not_poison_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, bare = _init_repo_with_origin(tmp_path)
    builder, reviewer, mock_gh, _log = _write_mock_scripts(tmp_path)
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path(os.environ['HARNESS_EVAL_OUT']).write_text(json.dumps("
        "{'valid': True, 'sample_size': 1, 'metrics': {'quality': 9.0}}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    _write_toml(repo, builder, reviewer, mock_gh, pr_auto_merge=False)
    py = sys.executable.replace("\\", "/")
    with (repo / "harness.toml").open("a", encoding="utf-8") as fh:
        fh.write(
            '\n[eval]\nenabled = true\n[[evals]]\nname = "probe"\ninline = true\nmin_samples = 1\n'
            f'command = "{py} {probe.as_posix()}"\n'
            '[evals.metrics]\nquality = { direction = "higher", tolerance = 0.2 }\n'
        )
    git(repo, "commit", "-am", "chore: add eval")
    git(repo, "push", "origin", "main")
    cfg = load_config(repo)
    save_baseline(cfg.state_path, "probe", git(repo, "rev-parse", "HEAD~1"), {"quality": 8.0})
    baseline = load_baseline(cfg.state_path, "probe")

    def merge_new_task(title: str):
        task = create_task(cfg.tasks_path, title)
        paused = run_task(cfg, task)
        assert (paused.status, paused.eval_verdict) == ("needs-human", "improved"), paused.note
        ok, st, err = approve_task(cfg, task.id)
        assert ok, err
        return st

    _on_gh_merge(
        mock_gh,
        f"""
tip = subprocess.check_output(["git", "-C", {str(bare)!r}, "for-each-ref", "--sort=-refname",
                               "--count=1", "--format=%(refname)", "refs/heads/task"], text=True).strip()
subprocess.run(["git", "-C", {str(bare)!r}, "branch", "-f", "main", tip], check=True)
""",
    )
    pre_sha = git(repo, "rev-parse", "main")
    (repo / "README.md").write_text("# Local edit\n", encoding="utf-8")
    st = merge_new_task("Merge while primary is dirty")

    assert st.status == "done"
    assert git(bare, "rev-parse", "main") != pre_sha
    assert sync_focus_branch(repo, "origin", "main") == ""
    assert git(repo, "rev-parse", "main") == pre_sha
    assert st.landed_commit == ""
    assert "main not synced" in st.note
    assert load_baseline(cfg.state_path, "probe") == baseline

    # Once the checkout is clean, the next merge syncs main and anchors the baseline to it.
    git(repo, "checkout", "--", "README.md")
    monkeypatch.setenv("MOCK_BUILD_MODE", "protected")
    st = merge_new_task("Merge while primary is clean")
    assert st.landed_commit == git(repo, "rev-parse", "main") == git(bare, "rev-parse", "main")
    assert "not synced" not in st.note
    assert load_baseline(cfg.state_path, "probe")["commit"] == st.landed_commit


def test_pr_approve_rebases_and_verifies_when_remote_moved(tmp_path: Path) -> None:
    repo, bare = _init_repo_with_origin(tmp_path)
    builder, reviewer, mock_gh, gh_log = _write_mock_scripts(tmp_path)
    _write_toml(repo, builder, reviewer, mock_gh, pr_auto_merge=False)
    cfg = load_config(repo)
    task = create_task(cfg.tasks_path, "Approve after remote moved")
    assert run_task(cfg, task).gate_reason == "manual"

    # A teammate lands an `app/` package that shadows app.py: no conflict, but the check goes red.
    other = tmp_path / "other"
    git(tmp_path, "clone", str(bare), str(other))
    git(other, "config", "user.name", "Teammate")
    git(other, "config", "user.email", "teammate@example.com")
    (other / "app").mkdir()
    (other / "app" / "__init__.py").write_text("VALUE = 0\n", encoding="utf-8")
    git(other, "add", "-A")
    git(other, "commit", "-m", "feat: shadow app")
    git(other, "push", "origin", "main")

    ok, st, err = approve_task(cfg, task.id)
    assert not ok and "Post-rebase check `python-syntax` failed" in err
    assert (st.status, st.gate_reason) == ("needs-human", "escalation")
    assert load_state(cfg.state_path, task.id).gate_reason == "escalation"
    assert (cfg.resolved_worktree_dir / task.id).exists()
    assert ["pr", "merge"] not in [c["args"][:2] for c in _read_jsonl(gh_log)]
    assert not approve_task(cfg, task.id)[0]  # plain re-approve stays blocked on escalation

    # After upstream is fixed, a forced approve re-verifies, pushes the rebased branch, and merges.
    (other / "app" / "__init__.py").write_text("VALUE = 5\n", encoding="utf-8")
    git(other, "commit", "-am", "fix: app value")
    git(other, "push", "origin", "main")
    ok, st, err = approve_task(cfg, task.id, force=True)
    assert ok, err
    assert git(bare, "merge-base", "main", f"task/{task.id}") == git(bare, "rev-parse", "main")
    assert [c["args"][:2] for c in _read_jsonl(gh_log)][-1] == ["pr", "merge"]
    summary = (cfg.summaries_path / f"{task.id}.md").read_text(encoding="utf-8")
    assert "Checks (1/1 passed): `python-syntax` PASS" in summary
