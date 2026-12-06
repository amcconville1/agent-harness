"""Regression tests for audit findings: approve preconditions, locks, globs, process trees, PR sync, and safety."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from harness import cli
from harness.board import make_handler
from harness.config import load_config
from harness.eval_gate import save_baseline
from harness.git_ops import (
    MergeOutcome,
    GitError,
    changed_files,
    ensure_worktree,
    file_lock,
    git,
    head_sha,
    match_protected,
    sync_focus_branch,
    task_lock,
    task_lock_path,
)
from harness.loop import approve_task, land_task, run_task, tick_once
from harness.runners import run_process_tree
from harness.tasks import create_task, latest_task_verification, list_tasks, load_state, log_event, save_state


@contextmanager
def _serve(cfg):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    port = server.server_address[1]
    cfg_port = type(cfg)(**{**cfg.__dict__, "board_port": port})
    server.RequestHandlerClass = make_handler(cfg_port)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        yield port, cfg_port
    finally:
        server.shutdown()
        server.server_close()


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "init")
    return repo


def test_match_protected_root_anchor_and_mid_globstar() -> None:
    pats = ("AGENTS.md", "src/**/*.rs", "docs/decisions/**")
    hits = match_protected(
        [
            "AGENTS.md",
            "tests/fixtures/AGENTS.md",
            "src/lib.rs",
            "src/a/b/player.rs",
            "src/a/b/readme.md",
            "docs/decisions/cam.md",
        ],
        pats,
    )
    assert hits == [
        "AGENTS.md",
        "src/lib.rs",
        "src/a/b/player.rs",
        "docs/decisions/cam.md",
    ]


def test_changed_files_catches_renamed_protected_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _branch = ensure_worktree(repo, tmp_path / "wts", "T-001", "main")
    git(wt, "mv", "AGENTS.md", "RENAMED.md")
    git(wt, "commit", "-m", "rename agents")
    files = changed_files(wt, "main")
    assert "AGENTS.md" in files
    assert match_protected(files, ("AGENTS.md",)) == ["AGENTS.md"]


def test_file_lock_recovers_stale_dead_pid_and_blocks_live_pid(tmp_path: Path) -> None:
    lp = tmp_path / "merge.lock"
    lp.write_text("99999999\n", encoding="ascii")
    with file_lock(lp, timeout_s=1.0):
        assert lp.is_file()
        assert int(lp.read_text(encoding="ascii").strip()) == os.getpid()
        # Live PID blocks a second acquirer immediately with timeout_s=0
        with pytest.raises(GitError, match="held by pid"):
            with file_lock(lp, timeout_s=0.0):
                pass
    assert not lp.exists()


def test_list_tasks_skips_malformed_file_without_crashing(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    good = create_task(tasks_dir, "Healthy task")
    (tasks_dir / "T-002.md").write_text("not valid frontmatter\n", encoding="utf-8")
    (tasks_dir / "T-003.md").write_text("+++\nid = [broken\n+++\nbody\n", encoding="utf-8")
    found = list_tasks(tasks_dir)
    assert [t.id for t in found] == [good.id]


def test_run_process_tree_kills_grandchild_on_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "spawner.py"
    script.write_text(
        f"""
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
Path({str(pid_file)!r}).write_text(str(child.pid), encoding="ascii")
time.sleep(30)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    rc, _out, _err, timed_out = run_process_tree(
        f'"{sys.executable}" "{script}"',
        cwd=tmp_path,
        shell=True,
        timeout_s=1,
    )
    assert timed_out is True
    assert rc == 124
    if pid_file.is_file():
        child_pid = int(pid_file.read_text(encoding="ascii").strip())
        # Give OS a moment to reap the killed child process
        time.sleep(0.2)
        from harness.git_ops import _pid_alive

        assert not _pid_alive(child_pid)


def test_approve_blocks_escalation_unless_forced_and_rechecks_on_rebase(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-wts"

[protected]
paths = ["AGENTS.md"]

[[checks]]
name = "value-check"
command = '{py} -B -c "import app; assert app.VALUE == 2"'
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "add harness.toml")
    cfg = load_config(repo)

    task = create_task(cfg.tasks_path, "Escalated task")
    wt, branch = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, task.id, cfg.focus_branch)
    (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    git(wt, "add", "app.py")
    git(wt, "commit", "-m", "set value 2")

    st = load_state(cfg.state_path, task.id)
    st.status = "needs-human"
    st.gate_reason = "escalation"
    st.branch = branch
    save_state(cfg.state_path, st)

    ok, _st, err = approve_task(cfg, task.id)
    assert ok is False
    assert "escalation" in err

    # Now switch to protected gate, but advance main so rebase triggers re-check failure
    st.gate_reason = "protected"
    save_state(cfg.state_path, st)
    (repo / "other.txt").write_text("moved\n", encoding="utf-8")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-m", "advance main")
    (wt / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    git(wt, "add", "app.py")
    git(wt, "commit", "-m", "break value")

    ok2, _st2, err2 = approve_task(cfg, task.id)
    assert ok2 is False
    assert "Post-rebase check" in err2

    # The worktree is already rebased, so a second plain approve must refuse rather than skip the red checks
    main_before = head_sha(repo)
    ok3, st3, err3 = approve_task(cfg, task.id)
    assert ok3 is False and "escalation" in err3
    assert st3.gate_reason == "escalation" and head_sha(repo) == main_before

    # Fix value -> land re-runs checks, records landed_commit and logs task.done
    (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    git(wt, "add", "app.py")
    git(wt, "commit", "-m", "fix value")
    st3 = land_task(cfg, task)
    assert st3.status == "done", st3.note
    assert st3.landed_commit
    events = [json.loads(l)["kind"] for l in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert "task.done" in events


def _checkout_cfg(tmp_path: Path, extra: str = ""):
    """Temp repo whose shell builder sets app.VALUE = 2; AGENTS.md is the tracked file tests dirty."""
    repo = _init_repo(tmp_path / "repo")
    builder = tmp_path / "builder.py"
    builder.write_text(
        "import subprocess\n"
        "from pathlib import Path\n"
        "Path('app.py').write_text('VALUE = 2\\n', encoding='utf-8')\n"
        "subprocess.run(['git', 'commit', '-am', 'feat: 2'], check=True)\n",
        encoding="utf-8",
    )
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-wts"

[pr]
enabled = false

[runners.b]
kind = "shell"
command = "{py}"
args = ["{builder.as_posix()}", "{{prompt_file}}"]

[tiers.build]
runner = "b"
model = "m1"

[[checks]]
name = "rules-check"
command = "git grep -q Rules -- AGENTS.md"
{extra}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "config")
    return load_config(repo)


def _prepared_worktree(cfg, task) -> Path:
    wt, _branch = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, task.id, cfg.focus_branch)
    (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    git(wt, "commit", "-am", "feat: 2")
    return wt


def _events(cfg) -> list[dict]:
    return [json.loads(line) for line in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]


def test_dirty_checkout_refusal_resumes_with_plain_approve(tmp_path: Path) -> None:
    cfg = _checkout_cfg(tmp_path)
    task = create_task(cfg.tasks_path, "Dirty checkout")
    (cfg.root / "AGENTS.md").write_text("# Rules v2\n", encoding="utf-8")

    st = run_task(cfg, task)
    assert (st.status, st.gate_reason) == ("needs-human", "checkout")
    assert "uncommitted tracked changes" in st.note
    assert f"harness task approve {task.id}" in st.note
    assert (cfg.resolved_worktree_dir / task.id).is_dir()
    assert git(cfg.root, "branch", "--list", st.branch)

    state_file = cfg.state_path / "tasks" / f"{task.id}.json"
    before = state_file.read_bytes()
    ok, _st, err = approve_task(cfg, task.id)
    assert ok is False
    assert "uncommitted tracked changes" in err
    assert state_file.read_bytes() == before

    git(cfg.root, "commit", "-am", "rules v2")
    ok, st, err = approve_task(cfg, task.id)
    assert ok is True, err
    assert st.status == "done"
    assert st.landed_commit == head_sha(cfg.root)
    kinds = [e["kind"] for e in _events(cfg)]
    assert "checks.post_rebase" in kinds and "task.done" in kinds


def test_checkout_approval_with_red_post_rebase_checks_needs_force(tmp_path: Path) -> None:
    cfg = _checkout_cfg(tmp_path)
    task = create_task(cfg.tasks_path, "Red after rebase")
    (cfg.root / "AGENTS.md").write_text("RED\n", encoding="utf-8")
    assert run_task(cfg, task).gate_reason == "checkout"
    git(cfg.root, "commit", "-am", "break the check")

    ok, _st, err = approve_task(cfg, task.id)
    assert ok is False and "Post-rebase check" in err
    # The branch is now rebased, so a second plain approve would not re-run the checks.
    ok, st, _err = approve_task(cfg, task.id)
    assert ok is False
    assert (st.status, st.gate_reason) == ("needs-human", "escalation")


def test_latest_task_verification_pure(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    assert latest_task_verification(path, "T-001") == ([], [])

    def checks(kind: str, name: str, ok: bool) -> list[dict]:
        steps = [{"name": name, "ok": ok, "duration_s": 1.0}]
        log_event(tmp_path, kind, task="T-001", ok=ok, steps=steps)
        return steps

    def review(round_num: int, passed: bool, findings: list[str]) -> dict:
        row = {"round": round_num, "passed": passed, "findings": findings}
        log_event(tmp_path, "review.end", task="T-001", runner="r", **row)
        return row

    # No boundary yet: every event counts, and with nothing green the latest checks.end wins
    checks("checks.end", "red-1", False)
    red = checks("checks.end", "red-2", False)
    checks("checks.post_rebase", "red-rebase", False)
    assert latest_task_verification(path, "T-001") == (red, [])

    with path.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n[1, 2]\n\n")
    log_event(tmp_path, "checks.end", task="T-002", ok=True, steps=[{"name": "other", "ok": True, "duration_s": 1}])
    assert latest_task_verification(path, "T-001") == (red, [])
    assert latest_task_verification(path, "T-404") == ([], [])

    # A green attempt supersedes an earlier red one, and a red post-rebase never overwrites it
    green = checks("checks.end", "green", True)
    r1 = review(1, False, ["[bug] a.py:1 x"])
    checks("checks.post_rebase", "red-rebase", False)
    r2 = review(2, True, [])
    assert latest_task_verification(path, "T-001") == (green, [r1, r2])
    rebased = checks("checks.post_rebase", "green-rebase", True)
    assert latest_task_verification(path, "T-001") == (rebased, [r1, r2])

    for boundary in ("task.start", "task.land.start"):
        log_event(tmp_path, boundary, task="T-002")
        assert latest_task_verification(path, "T-001") != ([], [])
        log_event(tmp_path, boundary, task="T-001")
        assert latest_task_verification(path, "T-001") == ([], [])
        steps, rev = checks("checks.end", boundary, True), review(3, True, [])
        assert latest_task_verification(path, "T-001") == (steps, [rev])


def test_approve_preserves_summary_escalates_on_recheck_fail_and_locks(tmp_path: Path) -> None:
    reviewer = tmp_path / "reviewer.py"
    reviewer.write_text("print('VERDICT: PASS')\n", encoding="utf-8")
    py = sys.executable.replace("\\", "/")
    cfg = _checkout_cfg(
        tmp_path,
        f"""
[protected]
paths = ["app.py"]

[runners.r]
kind = "shell"
command = "{py}"
args = ["{reviewer.as_posix()}", "{{prompt_file}}"]

[tiers.review]
runner = "r"
model = "m2"
""",
    )

    def advance_main(name: str, text: str) -> None:
        (cfg.root / name).write_text(text, encoding="utf-8")
        git(cfg.root, "add", name)
        git(cfg.root, "commit", "-m", f"update {name}")

    def paused(title: str):
        task = create_task(cfg.tasks_path, title)
        assert run_task(cfg, task).gate_reason == "protected"
        return task, cfg.state_path / "tasks" / f"{task.id}.json"

    def refused_as_escalation(tid: str, expected: str) -> None:
        before = head_sha(cfg.root)
        ok, _st, err = approve_task(cfg, tid)
        assert ok is False and expected in err
        assert load_state(cfg.state_path, tid).gate_reason == "escalation"
        ok, _st, err = approve_task(cfg, tid)
        assert ok is False and "paused for `escalation`" in err
        assert head_sha(cfg.root) == before

    broken, _ = paused("Red after rebase")
    conflict, _ = paused("Conflict")
    task, state_file = paused("Protected change")

    # A live lock refuses before touching state
    before = state_file.read_bytes()
    with task_lock(cfg.state_path, task.id), pytest.raises(GitError, match="lock"):
        approve_task(cfg, task.id)
    with _serve(cfg) as (port, _cfg), task_lock(cfg.state_path, task.id):
        base = f"http://127.0.0.1:{port}"
        headers = {"Content-Type": "application/json", "Origin": base}
        req = urllib.request.Request(f"{base}/api/task/{task.id}/approve", data=b"{}", headers=headers)
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 409
    assert state_file.read_bytes() == before

    # A dirty primary checkout leaves a `checkout` pause as it was
    st = load_state(cfg.state_path, task.id)
    st.gate_reason = "checkout"
    save_state(cfg.state_path, st)
    before = state_file.read_bytes()
    (cfg.root / "AGENTS.md").write_text("# Rules dirty\n", encoding="utf-8")
    ok, _st, err = approve_task(cfg, task.id)
    assert ok is False and "uncommitted tracked changes" in err
    assert state_file.read_bytes() == before
    git(cfg.root, "checkout", "--", "AGENTS.md")

    # Post-rebase check failure escalates
    advance_main("AGENTS.md", "RED\n")
    refused_as_escalation(broken.id, "Post-rebase check")
    git(cfg.root, "reset", "--hard", "HEAD~1")

    # Rebase conflict escalates
    advance_main("app.py", "VALUE = 3\n")
    refused_as_escalation(conflict.id, "Rebase conflict")
    git(cfg.root, "reset", "--hard", "HEAD~1")

    # focus_branch has not moved: the summary keeps the real check and review rows
    ok, st, err = approve_task(cfg, task.id)
    assert ok is True, err
    assert not [e for e in _events(cfg) if e["kind"] == "checks.post_rebase" and e["task"] == task.id]
    summary = (cfg.state_path / "summaries" / f"{task.id}.md").read_text(encoding="utf-8")
    assert "Checks (1/1 passed): `rules-check` PASS" in summary
    assert "Code review: PASS after 1 round(s)" in summary


def test_land_task_dirty_checkout_pauses_as_checkout(tmp_path: Path) -> None:
    cfg = _checkout_cfg(tmp_path)
    task = create_task(cfg.tasks_path, "Land dirty")
    wt = _prepared_worktree(cfg, task)
    (cfg.root / "AGENTS.md").write_text("# Rules v2\n", encoding="utf-8")
    st = land_task(cfg, task)
    assert (st.status, st.gate_reason) == ("needs-human", "checkout")
    assert "uncommitted tracked changes" in st.note
    assert f"harness task approve {task.id}" in st.note
    assert wt.is_dir()
    assert git(cfg.root, "branch", "--list", st.branch)


def test_rebase_conflict_still_pauses_as_escalation(tmp_path: Path) -> None:
    cfg = _checkout_cfg(tmp_path)
    task = create_task(cfg.tasks_path, "Conflict")
    _prepared_worktree(cfg, task)
    (cfg.root / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    git(cfg.root, "commit", "-am", "conflicting value")
    st = land_task(cfg, task)
    assert (st.status, st.gate_reason) == ("needs-human", "escalation")
    assert "Rebase conflict" in st.note


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("Primary repo /x has uncommitted tracked changes; commit or stash first.", "checkout"),
        ("Worktree has uncommitted tracked changes.", "escalation"),
    ],
)
def test_fast_forward_refusal_reason(tmp_path: Path, monkeypatch, error: str, reason: str) -> None:
    cfg = _checkout_cfg(tmp_path)
    task = create_task(cfg.tasks_path, "Late refusal")
    _prepared_worktree(cfg, task)
    monkeypatch.setattr("harness.loop.fast_forward", lambda *_a: MergeOutcome(ok=False, error=error))
    st = land_task(cfg, task)
    assert (st.status, st.gate_reason) == ("needs-human", reason)


def test_checkout_approval_does_not_advance_ungated_regressed_baseline(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "Path(os.environ['HARNESS_EVAL_OUT']).write_text(json.dumps("
        "{'schema': 1, 'suite': 'probe', 'valid': True, 'sample_size': 1, 'metrics': {'score': 1.0}}))\n",
        encoding="utf-8",
    )
    py = sys.executable.replace("\\", "/")
    cfg = _checkout_cfg(
        tmp_path,
        f"""
[eval]
enabled = true
soft_gate_on_regression = false

[[evals]]
name = "probe"
command = "{py} {probe.as_posix()}"
inline = true
min_samples = 1

[evals.metrics]
score = {{ direction = "higher", tolerance = 0.2 }}
""",
    )
    base = save_baseline(cfg.state_path, "probe", head_sha(cfg.root), {"score": 10.0})
    before = base.read_bytes()
    task = create_task(cfg.tasks_path, "Ungated regression")
    (cfg.root / "AGENTS.md").write_text("# Rules v2\n", encoding="utf-8")
    st = run_task(cfg, task)
    assert (st.gate_reason, st.eval_verdict) == ("checkout", "regressed")

    git(cfg.root, "commit", "-am", "rules v2")
    ok, st, err = approve_task(cfg, task.id)
    assert ok is True, err
    assert st.status == "done"
    assert base.read_bytes() == before


def test_reviewer_infra_error_retries_once_and_pauses_without_burning_round(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder = tmp_path / "builder.py"
    builder.write_text(
        """
import subprocess
from pathlib import Path
Path("app.py").write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-m", "feat: 42"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    reviewer = tmp_path / "reviewer.py"
    calls_file = tmp_path / "rev_calls.txt"
    reviewer.write_text(
        f"""
import sys
from pathlib import Path
p = Path({str(calls_file)!r})
p.write_text((p.read_text() if p.exists() else "") + "1\\n")
print("429 rate limit exceeded", file=sys.stderr)
sys.exit(1)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-wts"

[review]
max_rounds = 3

[runners.b]
kind = "shell"
command = "{py}"
args = ["{str(builder).replace(chr(92), '/')}", "{{prompt_file}}"]

[runners.r]
kind = "shell"
command = "{py}"
args = ["{str(reviewer).replace(chr(92), '/')}", "{{prompt_file}}"]

[tiers.build]
runner = "b"
model = "m1"

[tiers.review]
runner = "r"
model = "m2"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "config")
    cfg = load_config(repo)

    task = create_task(cfg.tasks_path, "Infra failure test")
    st = run_task(cfg, task)
    assert st.status == "needs-human"
    assert st.gate_reason == "infra"
    assert st.review_rounds == 0
    assert len(calls_file.read_text().splitlines()) == 2  # initial + 1 retry


def test_tick_recovers_crashed_running_task_and_guards_done_rerun(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\nworktree_dir = "../demo-wts"\n',
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "config")
    cfg = load_config(repo)

    t1 = create_task(cfg.tasks_path, "Crashed task")
    st = load_state(cfg.state_path, t1.id)
    st.status = "running"
    save_state(cfg.state_path, st)
    lp = task_lock_path(cfg.state_path, t1.id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text("99999999\n", encoding="ascii")

    tick_once(cfg)
    recovered = load_state(cfg.state_path, t1.id)
    assert recovered.status == "needs-human"
    assert recovered.gate_reason == "infra"
    assert not lp.exists()

    # Guard against re-running a done task without --force
    recovered.status = "done"
    save_state(cfg.state_path, recovered)
    with pytest.raises(ValueError, match="already done"):
        run_task(cfg, t1)


def test_land_task_supports_pr_mode_and_syncs_focus_branch(tmp_path: Path) -> None:
    bare = tmp_path / "origin.git"
    bare.mkdir(parents=True, exist_ok=True)
    git(bare, "init", "--bare", "-b", "main")
    repo = _init_repo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-u", "origin", "main")

    # Mock gh that actually fast-forwards bare origin/main on `pr merge`
    mock_gh = tmp_path / "mock_gh.py"
    mock_gh.write_text(
        f"""
import subprocess, sys
args = sys.argv[1:]
if args[:2] == ["pr", "create"]:
    print("https://github.com/example/demo/pull/55")
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    subprocess.run(["git", "-C", {str(bare)!r}, "branch", "-f", "main", "task/T-001"], check=True)
    print("merged")
    sys.exit(0)
print("ok")
""".strip()
        + "\n",
        encoding="utf-8",
    )
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-wts"

[pr]
enabled = true
command = "{str(mock_gh).replace(chr(92), '/')}"
remote = "origin"
draft = true
auto_merge = true
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "config")
    git(repo, "push", "origin", "main")
    cfg = load_config(repo)

    task = create_task(cfg.tasks_path, "Land via PR")
    wt, _branch = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, task.id, cfg.focus_branch)
    (wt / "app.py").write_text("VALUE = 77\n", encoding="utf-8")
    git(wt, "add", "app.py")
    git(wt, "commit", "-m", "feat: 77")
    expected_sha = head_sha(wt)

    st = land_task(cfg, task)
    assert st.status == "done"
    assert st.pr_url == "https://github.com/example/demo/pull/55"
    assert st.landed_commit == expected_sha
    assert head_sha(cfg.root) == expected_sha
    assert (cfg.root / "app.py").read_text(encoding="utf-8") == "VALUE = 77\n"


def test_artifact_endpoint_sets_sandbox_csp_for_svg(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\nworktree_dir = "../demo-wts"\n',
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "config")
    cfg = load_config(repo)
    art_dir = cfg.artifacts_path / "T-001"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "proof.svg").write_text("<svg><script>alert(1)</script></svg>", encoding="utf-8")

    with _serve(cfg) as (port, _):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/task/T-001/artifacts/proof.svg") as resp:
            assert resp.headers.get("Content-Security-Policy") == "sandbox"
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"


def test_run_logs_agent_timeout_config_and_parallel_tick(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    # Builder creates a task-unique file and sleeps briefly so 2 parallel tasks overlap cleanly
    builder = tmp_path / "parallel_builder.py"
    builder.write_text(
        """
import re, subprocess, sys, time
from pathlib import Path
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
m = re.search(r"task (T-\\d+)", prompt)
tid = m.group(1) if m else "T-000"
time.sleep(0.25)
Path(f"{tid}.txt").write_text(f"done {tid}\\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-m", f"feat: {tid}"], check=True)
print(f"built {tid}")
""".strip()
        + "\n",
        encoding="utf-8",
    )
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-wts"

[loop]
concurrency = 2
agent_timeout_s = 45

[runners.b]
kind = "shell"
command = "{py}"
args = ["{str(builder).replace(chr(92), '/')}", "{{prompt_file}}"]

[tiers.build]
runner = "b"
model = "m1"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "config")
    cfg = load_config(repo)
    assert cfg.agent_timeout_s == 45

    t1 = create_task(cfg.tasks_path, "Task one")
    t2 = create_task(cfg.tasks_path, "Task two")
    for t in (t1, t2):
        st = load_state(cfg.state_path, t.id)
        st.status = "ready"
        save_state(cfg.state_path, st)

    ran = tick_once(cfg)
    assert len(ran) == 2
    assert all(s.status == "done" for s in ran)
    # Both merged cleanly via merge_lock and wrote per-call run logs
    assert (cfg.root / f"{t1.id}.txt").is_file()
    assert (cfg.root / f"{t2.id}.txt").is_file()
    log1 = cfg.state_path / "runs" / t1.id / "build-01.log"
    assert log1.is_file()
    text1 = log1.read_text(encoding="utf-8")
    assert "=== PROMPT ===" in text1 and f"built {t1.id}" in text1


def test_read_recent_events_tails_large_file(tmp_path: Path) -> None:
    from harness.board import _read_recent_events

    ev = tmp_path / "events.jsonl"
    # Write > 80 KiB of events so tail-seeking drops early lines
    lines = [json.dumps({"i": i, "pad": "x" * 100}) for i in range(700)]
    ev.write_text("\n".join(lines) + "\n", encoding="utf-8")
    recent = _read_recent_events(ev, limit=10, max_bytes=8192)
    assert len(recent) == 10
    assert recent[0]["i"] == 699
    assert recent[-1]["i"] == 690


def test_utf8_bom_config_task_and_porcelain_paths(tmp_path: Path) -> None:
    from harness.ticket_review import _porcelain_paths

    # UTF-8 with BOM (PowerShell 5.1 default) loads cleanly for both harness.toml and T-*.md
    repo = tmp_path / "bom_repo"
    repo.mkdir()
    (repo / "harness.toml").write_bytes(b'\xef\xbb\xbf[project]\nname = "bom"\n')
    cfg = load_config(repo)
    assert cfg.project_name == "bom"
    (repo / "tasks").mkdir()
    (repo / "tasks" / "T-001.md").write_bytes(b'\xef\xbb\xbf+++\nid = "T-001"\ntitle = "BOM"\n+++\nBody\n')
    assert [t.id for t in list_tasks(cfg.tasks_path)] == ["T-001"]

    # Stripped leading space from `git status --porcelain` still preserves full path
    assert _porcelain_paths("M tasks/T-001.md\n?? extra.txt") == {"tasks/T-001.md", "extra.txt"}
    assert _porcelain_paths(" M tasks/T-001.md") == {"tasks/T-001.md"}
