"""End-to-end and unit tests for agent-harness using real temp git repos and mock runners."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

from harness.board import make_handler
from harness.config import CheckSpec, ConfigError, HarnessConfig, RunnerSpec, load_config
from harness.git_ops import git, head_sha, match_protected
from harness.loop import _build_prompt, run_task, tick_once
from harness.runners import build_argv
from harness.tasks import Task, create_task, is_paused, load_state, save_state, set_paused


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


def _write_mock_scripts(tmp_path: Path) -> tuple[Path, Path]:
    builder = tmp_path / "mock_builder.py"
    builder.write_text(
        """
import os, subprocess, sys
from pathlib import Path

mode = os.environ.get("MOCK_BUILD_MODE", "ok")
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
target = Path("protected_doc.md") if mode == "protected" else Path("app.py")
if mode == "fail_then_fix" and "Review round 1 findings" not in prompt:
    target.write_text("VALUE = 2  # needs polish\\n", encoding="utf-8")
elif mode == "ok" and "T-002" in prompt:
    target.write_text("VALUE = 43\\n", encoding="utf-8")
else:
    target.write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], check=True)
st = subprocess.run(["git", "diff", "--cached", "--quiet"])
if st.returncode != 0:
    subprocess.run(["git", "commit", "-m", "feat: update value"], check=True)
else:
    subprocess.run(["git", "commit", "--allow-empty", "-m", "chore: address review"], check=True)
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
    print("VERDICT: FIX\\napp.py:1 use VALUE = 42")
elif mode == "always_fix":
    print("VERDICT: FIX\\napp.py:1 still unhappy")
elif mode == "revise_ticket" and "Pre-build ticket review" in prompt:
    print("VERDICT: REVISE\\n- [already-exists] app.py already defines VALUE; modify it instead of a new module")
elif mode == "require_rules_marker" and "Pre-build ticket review" in prompt:
    if "SECOND-ORDER-MARKER" in prompt:
        print("VERDICT: PASS")
    else:
        print("VERDICT: REVISE\\n- [other] missing project ruleset")
else:
    print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return builder, reviewer


def _write_harness_toml(
    repo: Path,
    builder: Path,
    reviewer: Path,
    *,
    max_rounds: int = 3,
    require_ticket_review: bool = False,
    ticket_rules: str = "",
) -> None:
    py = sys.executable.replace("\\", "/")
    b = str(builder).replace("\\", "/")
    r = str(reviewer).replace("\\", "/")
    rules_line = f'ticket_rules = "{ticket_rules}"\n' if ticket_rules else ""
    req_line = f"require_ticket_review = {'true' if require_ticket_review else 'false'}\n"
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo-game"
focus_branch = "main"
worktree_dir = "../demo-worktrees"

[protected]
paths = ["harness.toml", "protected_*.md", "docs/decisions/**"]

[loop]
concurrency = 2
build_max_attempts = 3

[review]
max_rounds = {max_rounds}
require_different = true
{req_line}{rules_line}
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


def test_build_argv_supports_all_vendors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("harness.runners.resolve_command", lambda c: c)
    pf = tmp_path / "p.md"
    for kind, cmd, model, expected in [
        ("gemini", "gemini", "gemini-2.5-pro", ["gemini", "-m", "gemini-2.5-pro", "-p", "", "--yolo"]),
        ("claude", "claude", "sonnet", ["claude", "-p", "--model", "sonnet", "--output-format", "json", "--permission-mode", "auto"]),
        ("codex", "codex", "o3", ["codex", "exec", "--model", "o3", "--sandbox", "workspace-write", "-"]),
        ("cursor", "agent", "gpt-5", ["agent", "-p", "--model", "gpt-5"]),
    ]:
        argv, stdin = build_argv(RunnerSpec(kind, kind, cmd), model, False, pf)
        assert argv == expected
        assert stdin is True


def test_build_argv_claude_readonly_and_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("harness.runners.resolve_command", lambda c: c)
    pf = tmp_path / "p.md"
    base = ["claude", "-p", "--model", "sonnet", "--output-format", "json"]
    argv, _ = build_argv(RunnerSpec("claude", "claude", "claude"), "sonnet", True, pf)
    assert argv == base
    for args in [("--permission-mode", "bypassPermissions"), ("--permission-mode=dontAsk",), ("--dangerously-skip-permissions",)]:
        argv, _ = build_argv(RunnerSpec("claude", "claude", "claude", args), "sonnet", False, pf)
        assert argv == [*base, *args]


def test_build_argv_gemini_approval_mode_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("harness.runners.resolve_command", lambda c: c)
    pf = tmp_path / "p.md"
    for args in [("--approval-mode", "auto_edit"), ("--approval-mode=plan",)]:
        argv, _ = build_argv(RunnerSpec("gemini", "gemini", "gemini", args), "m", False, pf)
        assert argv == ["gemini", "-m", "m", "-p", "", *args]


def test_match_protected_globs() -> None:
    pats = ("harness.toml", "docs/decisions/**", ".claude/**")
    hits = match_protected(["src/main.rs", "docs/decisions/camera.md", "harness.toml", "README.md"], pats)
    assert hits == ["docs/decisions/camera.md", "harness.toml"]


def test_end_to_end_review_fix_and_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    cfg = load_config(repo)

    monkeypatch.setenv("MOCK_BUILD_MODE", "fail_then_fix")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "fix_once")

    task = create_task(cfg.tasks_path, "Update value to 42", brief="B-001", body="Set VALUE = 42 in app.py")
    st = run_task(cfg, task)

    assert st.status == "done"
    assert st.review_rounds == 2
    assert st.executed_by == "mock_build:builder-v1"
    assert st.reviewed_by == "mock_review:reviewer-v1"
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 42"
    assert not (cfg.resolved_worktree_dir / task.id).exists()  # cleaned up after merge


def test_review_caps_at_three_rounds_and_pauses_for_human(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer, max_rounds=3)
    cfg = load_config(repo)

    monkeypatch.setenv("MOCK_BUILD_MODE", "ok")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "always_fix")

    task = create_task(cfg.tasks_path, "Cap review loops")
    st = run_task(cfg, task)

    assert st.status == "needs-human"
    assert st.review_rounds == 3
    assert "human review required" in st.note.lower()
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 1"


def test_post_rebase_rechecks_and_blocks_broken_semantic_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When focus_branch moves mid-task and breaks checks after rebase, never fast-forward."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "limit.py").write_text("MAX_VALUE = 100\n", encoding="utf-8")
    git(repo, "add", "limit.py")
    git(repo, "commit", "-m", "feat: add limit")

    # Builder writes VALUE = 42, and simulates another task landing limit.py MAX_VALUE = 10 on main
    builder = tmp_path / "racing_builder.py"
    builder.write_text(
        f"""
import subprocess
from pathlib import Path

Path("app.py").write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
st = subprocess.run(["git", "diff", "--cached", "--quiet"])
if st.returncode != 0:
    subprocess.run(["git", "commit", "-m", "feat: set value 42"], check=True)
else:
    subprocess.run(["git", "commit", "--allow-empty", "-m", "chore: retry"], check=True)

main_repo = Path({str(repo)!r})
lim = main_repo / "limit.py"
if "MAX_VALUE = 100" in lim.read_text(encoding="utf-8"):
    lim.write_text("MAX_VALUE = 10\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main_repo), "add", "limit.py"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "commit", "-m", "feat: lower max to 10"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    py = sys.executable.replace("\\", "/")
    toml = (repo / "harness.toml").read_text(encoding="utf-8")
    toml = toml.replace(
        'import app; assert app.VALUE >= 1',
        'import app, limit; assert app.VALUE <= limit.MAX_VALUE',
    )
    toml = toml.replace("build_max_attempts = 3", "build_max_attempts = 1")
    (repo / "harness.toml").write_text(toml, encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "test: add cross-file limit check")

    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")
    task = create_task(cfg.tasks_path, "Race against main limit change")
    st = run_task(cfg, task)

    assert st.status == "needs-human"
    assert "post-rebase" in st.note.lower()
    # Main must NOT have received the broken VALUE = 42 commit
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 1"
    events = [json.loads(line) for line in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(e.get("kind") == "checks.post_rebase" and e.get("ok") is False for e in events)


def test_post_rebase_rechecks_and_lands_when_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When focus_branch moves with a compatible commit, post-rebase checks run and merge lands."""
    repo = _init_repo(tmp_path / "repo")
    builder = tmp_path / "compat_builder.py"
    builder.write_text(
        f"""
import subprocess
from pathlib import Path

Path("app.py").write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "-m", "feat: set value 42"], check=True)

main_repo = Path({str(repo)!r})
extra = main_repo / "other.txt"
if not extra.exists():
    extra.write_text("unrelated\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main_repo), "add", "other.txt"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "commit", "-m", "chore: unrelated"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    task = create_task(cfg.tasks_path, "Compatible concurrent main commit")
    st = run_task(cfg, task)

    assert st.status == "done"
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 42"
    assert (repo / "other.txt").exists()
    events = [json.loads(line) for line in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(e.get("kind") == "checks.post_rebase" and e.get("ok") is True for e in events)


def test_protected_path_pauses_for_human_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    cfg = load_config(repo)

    monkeypatch.setenv("MOCK_BUILD_MODE", "protected")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    task = create_task(cfg.tasks_path, "Edit protected doc")
    st = run_task(cfg, task)

    assert st.status == "needs-human"
    assert "protected_doc.md" in st.protected_paths
    assert not (repo / "protected_doc.md").exists()


def test_tick_respects_pause_and_dependencies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_BUILD_MODE", "ok")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    t1 = create_task(cfg.tasks_path, "First task")
    t2 = create_task(cfg.tasks_path, "Second task", depends_on=[t1.id])
    for t in (t1, t2):
        st = load_state(cfg.state_path, t.id)
        st.status = "ready"
        save_state(cfg.state_path, st)

    set_paused(cfg.state_path, True)
    assert is_paused(cfg.state_path)
    assert tick_once(cfg) == []

    set_paused(cfg.state_path, False)
    ran = tick_once(cfg)
    assert [r.id for r in ran] == [t1.id, t2.id]
    assert all(r.status == "done" for r in ran)


def test_board_api_and_same_origin_guard(tmp_path: Path) -> None:
    from http.server import ThreadingHTTPServer

    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    cfg = load_config(repo)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    port = server.server_address[1]
    # Rebind handler with actual ephemeral port
    cfg_port = type(cfg)(**{**cfg.__dict__, "board_port": port})
    server.RequestHandlerClass = make_handler(cfg_port)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/overview") as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["project"]["name"] == "demo-game"

        # Cross-origin POST must be refused (403)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/pause",
            data=b'{"paused": true}',
            headers={"Content-Type": "application/json", "Origin": "http://evil.example"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 403

        # Same-origin POST succeeds
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/pause",
            data=b'{"paused": true}',
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
            method="POST",
        )
        with urllib.request.urlopen(req_ok) as resp:
            assert json.loads(resp.read().decode("utf-8"))["paused"] is True
        assert is_paused(cfg_port.state_path)
    finally:
        server.shutdown()
        server.server_close()


def test_board_diff_run_and_revert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from http.server import ThreadingHTTPServer
    import time

    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_BUILD_MODE", "ok")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    port = server.server_address[1]
    cfg_port = type(cfg)(**{**cfg.__dict__, "board_port": port})
    server.RequestHandlerClass = make_handler(cfg_port)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    def _post(path: str, payload: dict | None = None) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _get(path: str) -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        # Invalid task IDs are rejected with 400
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/task/bad-id/diff")
        assert exc.value.code == 400

        with pytest.raises(urllib.error.HTTPError) as exc_post:
            _post("/api/task/bad-id/run")
        assert exc_post.value.code == 400

        # Create task and trigger live background run
        created = _post("/api/task/new", {"title": "Set value via board", "brief": "B-001", "ready": True})
        tid = created["id"]
        started = _post(f"/api/task/{tid}/run")
        assert started["ok"] is True

        # Wait for background worker to finish and merge
        deadline = time.time() + 15.0
        row = None
        while time.time() < deadline:
            ov = _get("/api/overview")
            row = next((t for t in ov["tasks"] if t["id"] == tid), None)
            if row and row["status"] == "done":
                break
            time.sleep(0.1)
        assert row is not None and row["status"] == "done"
        assert row["landed_commit"]
        assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 42"

        # Drop a visual artifact and verify Evidence Strip API serves it safely
        art_dir = cfg_port.artifacts_path / tid
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "clip.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        (art_dir / "secret.txt").write_text("ignore", encoding="utf-8")

        # Diff endpoint returns changed file, patch, and safe visual artifacts only
        diff = _get(f"/api/task/{tid}/diff")
        assert "app.py" in diff["files"]
        assert "VALUE = 42" in diff["diff"]
        assert [a["name"] for a in diff["artifacts"]] == ["clip.webp"]

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/task/{tid}/artifacts/clip.webp") as resp:
            assert resp.headers["Content-Type"] == "image/webp"
            assert resp.read().startswith(b"RIFF")

        with pytest.raises(urllib.error.HTTPError) as exc_art:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/task/{tid}/artifacts/secret.txt")
        assert exc_art.value.code == 404

        # Revert endpoint undoes the merged commit cleanly
        reverted = _post(f"/api/task/{tid}/revert")
        assert reverted["ok"] is True
        assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 1"
        ov_after = _get("/api/overview")
        row_after = next(t for t in ov_after["tasks"] if t["id"] == tid)
        assert row_after["status"] == "parked"
        assert any(e.get("kind") == "task.reverted" and e.get("task") == tid for e in ov_after["events"])
    finally:
        server.shutdown()
        server.server_close()


def test_extract_review_reasons_tags_and_fallback() -> None:
    from harness.loop import _extract_review_reasons

    out = (
        "I inspected the files first.\n"
        "VERDICT: FIX\n"
        "- [missing-test] src/retry.py:42 add regression test for backoff ceiling\n"
        "- **[safety]** src/client.py:10 unhandled None can crash on missing header\n"
    )
    cats, findings = _extract_review_reasons(out)
    assert cats == ["missing-test", "safety"]
    assert len(findings) == 2
    assert all(f.startswith("[") for f in findings)


def test_task_template_and_rereview_scope(tmp_path: Path) -> None:
    from harness.loop import _review_prompt

    t = create_task(tmp_path / "tasks", "Add retry backoff")
    assert "## Source" in t.body
    assert "## Done when" in t.body
    assert "## Out of scope" in t.body
    assert "## Evidence" in t.body

    p2 = _review_prompt(t, "+diff", 2, prior_findings=["[bug] a.py:1 fix null"], checks_summary="pytest (1.0s)")
    assert "re-review" in p2.lower()
    assert "[bug] a.py:1 fix null" in p2
    assert "pytest (1.0s)" in p2


def test_missing_config_raises_helpful_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path)


_GOOD_TICKET_BODY = """## Source
- Issue #42: raise VALUE from 1 to 42.

## Done when
- [ ] `app.py` sets `VALUE = 42` and `python -B -c "import app; assert app.VALUE == 42"` passes.

## Out of scope
- Do not add new modules or touch README.md.

## Files to read
- `app.py`
"""


def test_parse_claude_json_envelope_unwraps_result_and_cost() -> None:
    from harness.loop import _review_passed
    from harness.runners import parse_runner_output

    raw = json.dumps({"type": "result", "result": "VERDICT: PASS\nLooks solid.", "total_cost_usd": 0.18})
    text, cost = parse_runner_output("claude", raw)
    assert cost == pytest.approx(0.18)
    assert _review_passed(text) is True


# Recorded `claude -p --model haiku --output-format json` stdout (session_id/uuid/paths trimmed).
_CLAUDE_REAL_RAW = (
    '{"type":"result","subtype":"success","is_error":false,"duration_ms":1115,'
    '"duration_api_ms":936,"num_turns":1,"result":"OK","total_cost_usd":0.00333313,'
    '"usage":{"input_tokens":2,"cache_creation_input_tokens":15814,'
    '"cache_read_input_tokens":16813,"output_tokens":4}}'
)


def test_parse_runner_usage_reads_real_claude_envelope() -> None:
    from harness.runners import parse_runner_output, parse_runner_usage

    assert parse_runner_usage("claude", _CLAUDE_REAL_RAW) == {
        "input": 2,
        "cache_write": 15814,
        "cache_read": 16813,
        "output": 4,
        "total": 32633,
        "turns": 1,
    }
    text, cost = parse_runner_output("claude", _CLAUDE_REAL_RAW)
    assert text == "OK"
    assert cost == pytest.approx(0.00333313)


def test_parse_runner_usage_edge_cases() -> None:
    from harness.runners import parse_runner_usage

    for kind in ("codex", "gemini", "shell"):
        assert parse_runner_usage(kind, _CLAUDE_REAL_RAW) is None
    for raw in ("", "   \n", "not json", "[1, 2]", '"x"', "{}", '{"num_turns": 2}', '{"usage": [1]}'):
        assert parse_runner_usage("claude", raw) is None, raw
    raw = json.dumps(
        {
            "num_turns": True,
            "usage": {"input_tokens": "5", "cache_creation_input_tokens": None,
                      "cache_read_input_tokens": False, "output_tokens": 7, "x": 1.5},
        }
    )
    assert parse_runner_usage("claude", raw) == {
        "input": 0, "cache_write": 0, "cache_read": 0, "output": 7, "total": 7, "turns": 0,
    }
    assert parse_runner_usage("claude", '{"usage": {}, "num_turns": 3.0}') == {
        "input": 0, "cache_write": 0, "cache_read": 0, "output": 0, "total": 0, "turns": 0,
    }


def test_run_agent_populates_usage_only_on_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness.runners as runners

    spec = RunnerSpec("claude", "claude", "claude")
    monkeypatch.setattr(runners, "resolve_command", lambda c: c)
    monkeypatch.setattr(runners, "run_process_tree", lambda *a, **k: (0, _CLAUDE_REAL_RAW, "", False))
    res = runners.run_agent(spec, "haiku", "hi", tmp_path)
    assert res.ok and res.stdout == "OK"
    assert res.usage is not None and res.usage["total"] == 32633 and res.usage["turns"] == 1

    monkeypatch.setattr(runners, "run_process_tree", lambda *a, **k: (124, _CLAUDE_REAL_RAW, "", True))
    res = runners.run_agent(spec, "haiku", "hi", tmp_path)
    assert res.timed_out and res.usage is None

    def boom(*a: object, **k: object) -> tuple[int, str, str, bool]:
        raise OSError("nope")

    monkeypatch.setattr(runners, "run_process_tree", boom)
    res = runners.run_agent(spec, "haiku", "hi", tmp_path)
    assert res.exit_code == 127 and res.usage is None

    shell = RunnerSpec("shell", "shell", sys.executable)
    monkeypatch.setattr(runners, "run_process_tree", lambda *a, **k: (0, _CLAUDE_REAL_RAW, "", False))
    res = runners.run_agent(shell, "m", "hi", tmp_path)
    assert res.ok and res.usage is None


def test_validate_task_template_catches_boilerplate(tmp_path: Path) -> None:
    from harness.tasks import validate_task_template

    blank = create_task(tmp_path / "tasks", "Default boilerplate task")
    issues = validate_task_template(blank)
    assert any("Untouched template placeholder" in i for i in issues)

    good = create_task(tmp_path / "tasks", "Update VALUE", body=_GOOD_TICKET_BODY)
    assert validate_task_template(good) == []


def test_ticket_review_injects_rules_and_invalidates_on_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness.loop import review_ticket
    from harness.tasks import parse_task_file, ticket_review_current

    repo = _init_repo(tmp_path / "repo")
    (repo / "docs").mkdir()
    (repo / "docs" / "ticket-bar.md").write_text("# Rules\nSECOND-ORDER-MARKER\n", encoding="utf-8")
    git(repo, "add", "docs/ticket-bar.md")
    git(repo, "commit", "-m", "docs: add ticket rules")

    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(
        repo,
        builder,
        reviewer,
        require_ticket_review=True,
        ticket_rules="docs/ticket-bar.md",
    )
    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "require_rules_marker")

    task = create_task(cfg.tasks_path, "Update VALUE", body=_GOOD_TICKET_BODY)
    passed, findings, _ = review_ticket(cfg, task)
    assert passed is True
    assert findings == []
    st = load_state(cfg.state_path, task.id)
    assert ticket_review_current(task, st) is True

    # Editing the ticket body invalidates the cached pass
    assert task.path is not None
    task.path.write_text(task.path.read_text(encoding="utf-8") + "\n- Extra bullet\n", encoding="utf-8")
    edited = parse_task_file(task.path)
    assert ticket_review_current(edited, st) is False


def test_require_ticket_review_blocks_ready_and_run_until_pass_or_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import cli

    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer, require_ticket_review=True)
    cfg = load_config(repo)

    task = create_task(cfg.tasks_path, "Update VALUE", body=_GOOD_TICKET_BODY)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "revise_ticket")

    # CLI `task ready` refuses to promote when ticket review fails
    rc = cli.main(["--project", str(repo), "task", "ready", task.id])
    assert rc == 1
    st = load_state(cfg.state_path, task.id)
    assert st.status == "draft"
    assert st.ticket_review == "revise"
    assert any("already-exists" in f for f in st.ticket_findings)

    # `run_task` pauses before creating a worktree when ticket review fails
    st_run = run_task(cfg, task)
    assert st_run.status == "needs-human"
    assert not (cfg.resolved_worktree_dir / task.id).exists()

    # `--force` overrides the gate for `task ready` and `run_task`
    assert cli.main(["--project", str(repo), "task", "ready", task.id, "--force"]) == 0
    assert load_state(cfg.state_path, task.id).status == "ready"

    monkeypatch.setenv("MOCK_BUILD_MODE", "ok")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")
    st_ok = run_task(cfg, task)
    assert st_ok.status == "done"
    assert st_ok.ticket_review == "pass"


def test_board_ticket_review_and_ready_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from http.server import ThreadingHTTPServer

    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer, require_ticket_review=True)
    cfg = load_config(repo)

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    port = server.server_address[1]
    cfg_port = type(cfg)(**{**cfg.__dict__, "board_port": port})
    server.RequestHandlerClass = make_handler(cfg_port)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    def _post(path: str, payload: dict | None = None) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        task = create_task(cfg.tasks_path, "Update VALUE", body=_GOOD_TICKET_BODY)
        monkeypatch.setenv("MOCK_REVIEW_MODE", "revise_ticket")

        res = _post(f"/api/task/{task.id}/review-ticket")
        assert res["ok"] is True and res["passed"] is False
        assert res["findings"]

        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"/api/task/{task.id}/ready")
        assert exc.value.code == 409

        monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")
        ok = _post(f"/api/task/{task.id}/ready")
        assert ok["ok"] is True
        assert load_state(cfg.state_path, task.id).status == "ready"
    finally:
        server.shutdown()
        server.server_close()


def test_batched_checks_collect_all_fast_failures_and_skip_heavy_check(tmp_path: Path) -> None:
    from harness.config import CheckSpec
    from harness.loop import _format_check_failures, _trim_output, run_project_checks

    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    base = load_config(repo)
    py = sys.executable
    marker = tmp_path / "heavy_ran.txt"
    cfg = type(base)(
        **{
            **base.__dict__,
            "checks": (
                CheckSpec("fast-a", f'"{py}" -c "import sys; print(\'ERR_A\'); sys.exit(1)"', continue_on_fail=True),
                CheckSpec("fast-b", f'"{py}" -c "import sys; print(\'ERR_B\'); sys.exit(1)"', continue_on_fail=True),
                CheckSpec("heavy", f'"{py}" -c "from pathlib import Path; Path({str(marker)!r}).write_text(\'ran\')"', continue_on_fail=False),
            ),
        }
    )

    ok, results = run_project_checks(cfg, repo)
    assert ok is False
    assert [r.name for r in results] == ["fast-a", "fast-b"]
    assert not marker.exists()
    names, detail = _format_check_failures(results)
    assert names == "fast-a, fast-b"
    assert "ERR_A" in detail and "ERR_B" in detail

    big = "HEAD_ROOT_CAUSE\n" + ("x" * 5000) + "\nTAIL_SUMMARY"
    trimmed = _trim_output(big, limit=500)
    assert "HEAD_ROOT_CAUSE" in trimmed
    assert "TAIL_SUMMARY" in trimmed
    assert "omitted" in trimmed


def test_loop_env_passes_configured_vars_to_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder = tmp_path / "env_builder.py"
    builder.write_text(
        """
import os, subprocess
from pathlib import Path

assert os.environ.get("AGENT_SANDBOX_MARKER") == "active", "missing loop.env marker"
Path("app.py").write_text("VALUE = 99\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "-m", "feat: env verified"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    toml = (repo / "harness.toml").read_text(encoding="utf-8")
    toml += '\n[loop.env]\nAGENT_SANDBOX_MARKER = "active"\n'
    (repo / "harness.toml").write_text(toml, encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: set loop.env")

    cfg = load_config(repo)
    assert cfg.loop_env == {"AGENT_SANDBOX_MARKER": "active"}
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    task = create_task(cfg.tasks_path, "Verify loop.env propagation")
    st = run_task(cfg, task)
    assert st.status == "done"
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 99"


def test_visual_gate_paths_and_task_human_gate_pause_while_mechanical_auto_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder = tmp_path / "tier_builder.py"
    builder.write_text(
        """
import os, subprocess, sys
from pathlib import Path

mode = os.environ.get("TIER_MODE", "mechanical")
if mode == "visual":
    Path("assets").mkdir(exist_ok=True)
    Path("assets/hero.scene").write_text("pose=1\\n", encoding="utf-8")
elif mode == "protected":
    Path("protected_doc.md").write_text("policy\\n", encoding="utf-8")
    Path("assets").mkdir(exist_ok=True)
    Path("assets/hero.scene").write_text("pose=2\\n", encoding="utf-8")
elif mode == "mechanical2":
    Path("app.py").write_text("VALUE = 43\\n", encoding="utf-8")
else:
    Path("app.py").write_text("VALUE = 42\\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-m", f"feat: {mode}"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    toml = (repo / "harness.toml").read_text(encoding="utf-8")
    toml = toml.replace(
        "require_different = true",
        'require_different = true\nvisual_gate_paths = ["assets/**", "scenes/**"]',
    )
    (repo / "harness.toml").write_text(toml, encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: configure visual_gate_paths")

    cfg = load_config(repo)
    assert cfg.visual_gate_paths == ("assets/**", "scenes/**")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    # Tier 1: mechanical diff auto-merges cleanly
    monkeypatch.setenv("TIER_MODE", "mechanical")
    t1 = create_task(cfg.tasks_path, "Mechanical fix")
    s1 = run_task(cfg, t1)
    assert s1.status == "done"
    assert s1.gate_reason == ""
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 42"

    # Tier 2 (glob): visual_gate_paths pauses with gate_reason == "visual"
    monkeypatch.setenv("TIER_MODE", "visual")
    t2 = create_task(cfg.tasks_path, "Visual tweak")
    s2 = run_task(cfg, t2)
    assert s2.status == "needs-human"
    assert s2.gate_reason == "visual"
    assert s2.visual_gate_paths == ["assets/hero.scene"]
    assert not (repo / "assets" / "hero.scene").exists()

    # Tier 2 (ticket flag): human_gate = "visual" pauses even on a mechanical file
    monkeypatch.setenv("TIER_MODE", "mechanical2")
    t3 = create_task(cfg.tasks_path, "Feel tweak flagged on ticket", human_gate="visual")
    s3 = run_task(cfg, t3)
    assert s3.status == "needs-human"
    assert s3.gate_reason == "visual"

    # Tier 3: protected takes precedence over visual when both match
    monkeypatch.setenv("TIER_MODE", "protected")
    t4 = create_task(cfg.tasks_path, "Both protected and visual")
    s4 = run_task(cfg, t4)
    assert s4.status == "needs-human"
    assert s4.gate_reason == "protected"
    assert "protected_doc.md" in s4.protected_paths


def test_board_request_changes_records_feedback_and_reruns_with_prompt_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from http.server import ThreadingHTTPServer
    import time

    repo = _init_repo(tmp_path / "repo")
    builder = tmp_path / "feedback_builder.py"
    builder.write_text(
        """
import subprocess, sys
from pathlib import Path

prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
if "LOWER_ARC_TOKEN" in prompt:
    Path("app.py").write_text("VALUE = 77\\n", encoding="utf-8")
else:
    Path("assets").mkdir(exist_ok=True)
    Path("assets/clip.scene").write_text("v1\\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], check=True)
st = subprocess.run(["git", "diff", "--cached", "--quiet"])
if st.returncode != 0:
    subprocess.run(["git", "commit", "-m", "feat: feedback iteration"], check=True)
else:
    subprocess.run(["git", "commit", "--allow-empty", "-m", "chore: noop"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    toml = (repo / "harness.toml").read_text(encoding="utf-8")
    toml = toml.replace(
        "require_different = true",
        'require_different = true\nvisual_gate_paths = ["assets/**"]',
    )
    (repo / "harness.toml").write_text(toml, encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: add visual_gate_paths")

    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    # Initial run pauses on visual gate
    task = create_task(cfg.tasks_path, "Visual task needing revision")
    st1 = run_task(cfg, task)
    assert st1.status == "needs-human"
    assert st1.gate_reason == "visual"

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    port = server.server_address[1]
    cfg_port = type(cfg)(**{**cfg.__dict__, "board_port": port})
    server.RequestHandlerClass = make_handler(cfg_port)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    def _post(path: str, payload: dict | None = None) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        # Empty feedback rejected
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"/api/task/{task.id}/request-changes", {"feedback": "   ", "rerun": False})
        assert exc.value.code == 400

        # Valid feedback with rerun=True preserves worktree and passes feedback to builder
        res = _post(
            f"/api/task/{task.id}/request-changes",
            {"feedback": "Apply LOWER_ARC_TOKEN to fix pose", "rerun": True},
        )
        assert res["ok"] is True
        assert res["rerun"] is True

        # Wait for rerun to finish (still touches assets/clip.scene so pauses again at visual gate with updated app.py!)
        deadline = time.time() + 15.0
        wt = cfg_port.resolved_worktree_dir / task.id
        while time.time() < deadline:
            cur = load_state(cfg_port.state_path, task.id)
            if cur.status == "needs-human" and (wt / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 77":
                break
            time.sleep(0.1)

        cur = load_state(cfg_port.state_path, task.id)
        assert cur.status == "needs-human"
        assert cur.gate_reason == "visual"
        assert cur.human_feedback == ["Apply LOWER_ARC_TOKEN to fix pose"]
        assert (wt / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 77"

        # Approve & merge clears gate_reason and lands updated branch
        app_res = _post(f"/api/task/{task.id}/approve")
        assert app_res["ok"] is True
        final = load_state(cfg_port.state_path, task.id)
        assert final.status == "done"
        assert final.gate_reason == ""
        assert final.visual_gate_paths == []
        assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 77"
    finally:
        server.shutdown()
        server.server_close()


def test_task_land_auto_merges_mechanical_and_pauses_visual_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import cli
    from harness.git_ops import ensure_worktree

    repo = _init_repo(tmp_path / "repo")
    builder, reviewer = _write_mock_scripts(tmp_path)
    _write_harness_toml(repo, builder, reviewer)
    toml = (repo / "harness.toml").read_text(encoding="utf-8")
    toml = toml.replace(
        "require_different = true",
        'require_different = true\nvisual_gate_paths = ["assets/**"]',
    )
    (repo / "harness.toml").write_text(toml, encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: configure visual gate")

    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")

    # Pre-built Tier 1 worktree auto-merges via `harness task land`
    t1 = create_task(cfg.tasks_path, "Prebuilt mechanical fix")
    wt1, _ = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, t1.id, cfg.focus_branch)
    (wt1 / "app.py").write_text("VALUE = 55\n", encoding="utf-8")
    git(wt1, "add", "app.py")
    git(wt1, "commit", "-m", "feat: prebuilt value")

    rc1 = cli.main(["--project", str(repo), "task", "land", t1.id])
    assert rc1 == 0
    assert load_state(cfg.state_path, t1.id).status == "done"
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 55"

    # Pre-built Tier 2 worktree pauses at needs-human with gate_reason == "visual"
    t2 = create_task(cfg.tasks_path, "Prebuilt visual tweak")
    wt2, _ = ensure_worktree(cfg.root, cfg.resolved_worktree_dir, t2.id, cfg.focus_branch)
    (wt2 / "assets").mkdir(exist_ok=True)
    (wt2 / "assets" / "pose.scene").write_text("ok\n", encoding="utf-8")
    git(wt2, "add", "assets/pose.scene")
    git(wt2, "commit", "-m", "feat: prebuilt visual")

    rc2 = cli.main(["--project", str(repo), "task", "land", t2.id])
    assert rc2 == 1
    st2 = load_state(cfg.state_path, t2.id)
    assert st2.status == "needs-human"
    assert st2.gate_reason == "visual"
    assert st2.visual_gate_paths == ["assets/pose.scene"]


def test_build_prompt_includes_task_check_commands(tmp_path: Path) -> None:
    cfg = HarnessConfig(root=tmp_path, project_name="demo", checks=(CheckSpec(name="unit", command="run-unit"),))
    cmds = ["pytest -q tests/a.py", 'python -c "print(1, 2)"']
    prompt = _build_prompt(cfg, Task(id="T-001", title="Demo", checks=cmds))
    assert "Automated checks that must pass: unit, task-check-1, task-check-2." in prompt
    for i, cmd in enumerate(cmds, 1):
        assert f"task-check-{i}: {cmd}\n" in prompt

    plain = _build_prompt(cfg, Task(id="T-001", title="Demo"))
    assert "Automated checks that must pass: unit." in plain and "task-check" not in plain
