"""Tests for workflow v2: two-part templates, ticket auto-revise loop, tick draft pickup, and PR summaries."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from harness import cli
from harness.config import load_config
from harness.git_ops import git
from harness.loop import review_and_revise_ticket, run_task, tick_once
from harness.tasks import (
    DEFAULT_TASK_BODY,
    _markdown_sections,
    create_task,
    load_state,
    parse_task_file,
    summary_file,
    validate_task_template,
)


_TWO_PART_GOOD_BODY = """## Summary
- Raise VALUE from 1 to 42 in `app.py`.

## Source
- Issue #12: update default threshold to 42.

## Done when
- [ ] `app.py` sets `VALUE = 42` and syntax check passes.

## Out of scope
- Do not touch `README.md` or add new modules.

<details><summary>Agent Context</summary>

## Files to read
- `app.py`

## Test plan
- `python -B -c "import app; assert app.VALUE == 42"`

## Evidence
- Text check output only.

</details>
"""

_LEGACY_FLAT_BODY = """## Source
- Issue #12: update VALUE to 42.

## Done when
- [ ] `app.py` sets `VALUE = 42`.

## Out of scope
- Do not add new modules.

## Files to read
- `app.py`
"""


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


def _write_mock_runners(tmp_path: Path) -> tuple[Path, Path, Path]:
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

    reviser = tmp_path / "mock_reviser.py"
    reviser.write_text(
        """
import os, re, sys
from pathlib import Path

mode = os.environ.get("MOCK_REVISE_MODE", "fix")
prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
m = re.search(r"Edit ONLY the ticket file `([^`]+)`", prompt)
if not m:
    sys.exit(2)
ticket_path = Path(m.group(1))
text = ticket_path.read_text(encoding="utf-8")
if mode == "fix":
    if "REVISED-OK" not in text:
        text = text.replace("## Out of scope", "## Out of scope\\n- REVISED-OK: narrow change to app.py only")
    ticket_path.write_text(text, encoding="utf-8", newline="\\n")
elif mode == "append":
    ticket_path.write_text(text + "\\n- revised\\n", encoding="utf-8", newline="\\n")
elif mode == "noop":
    pass
print("revised ticket")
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
if "Pre-build ticket review" in prompt:
    if mode == "always_revise":
        print("VERDICT: REVISE\\n- [scope] still too broad")
    elif mode == "require_revised_marker":
        if "REVISED-OK" in prompt:
            print("VERDICT: PASS")
        else:
            print("VERDICT: REVISE\\n- [scope] tighten Out of scope to app.py only")
    else:
        print("VERDICT: PASS")
else:
    if mode == "fix_once" and "Review round 1" in prompt:
        print("VERDICT: FIX\\n- [bug] app.py:1 set VALUE = 42")
    else:
        print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return builder, reviser, reviewer


def _write_toml(
    repo: Path,
    builder: Path,
    reviser: Path,
    reviewer: Path,
    *,
    require_ticket_review: bool = False,
    auto_revise_ticket: bool = False,
    ticket_max_rounds: int = 2,
) -> None:
    py = sys.executable.replace("\\", "/")
    b = str(builder).replace("\\", "/")
    f = str(reviser).replace("\\", "/")
    r = str(reviewer).replace("\\", "/")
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
require_ticket_review = {"true" if require_ticket_review else "false"}
ticket_max_rounds = {ticket_max_rounds}
auto_revise_ticket = {"true" if auto_revise_ticket else "false"}

[runners.mock_build]
kind = "shell"
command = "{py}"
args = ["{b}", "{{prompt_file}}"]

[runners.mock_fast]
kind = "shell"
command = "{py}"
args = ["{f}", "{{prompt_file}}"]

[runners.mock_review]
kind = "shell"
command = "{py}"
args = ["{r}", "{{prompt_file}}"]

[tiers.build]
runner = "mock_build"
model = "builder-v1"

[tiers.fast]
runner = "mock_fast"
model = "reviser-v1"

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


def test_two_part_task_template_validation_and_backward_compat(tmp_path: Path) -> None:
    assert "## Summary" in DEFAULT_TASK_BODY
    assert "## Source" in DEFAULT_TASK_BODY
    assert "## Done when" in DEFAULT_TASK_BODY
    assert "## Out of scope" in DEFAULT_TASK_BODY
    assert "<details><summary>Agent Context</summary>" in DEFAULT_TASK_BODY
    assert "## Files to read" in DEFAULT_TASK_BODY
    assert "## Test plan" in DEFAULT_TASK_BODY
    assert "## Evidence" in DEFAULT_TASK_BODY
    assert "</details>" in DEFAULT_TASK_BODY

    blank = create_task(tmp_path / "tasks", "Unfilled task")
    issues = validate_task_template(blank)
    assert any("Untouched template placeholder" in i for i in issues)

    two_part = create_task(tmp_path / "tasks", "Raise threshold", body=_TWO_PART_GOOD_BODY)
    assert validate_task_template(two_part) == []
    sections = _markdown_sections(two_part.body)
    assert "<details" not in sections["out of scope"].lower()
    assert "</details>" not in sections["evidence"].lower()
    assert sections["files to read"] == "- `app.py`"
    assert "assert app.VALUE == 42" in sections["test plan"]

    # Existing flat format (without Summary / Test plan / <details>) stays valid
    legacy = create_task(tmp_path / "tasks", "Legacy ticket", body=_LEGACY_FLAT_BODY)
    assert validate_task_template(legacy) == []


def test_config_loads_ticket_review_v2_fields_and_summaries_path(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviser, reviewer = _write_mock_runners(tmp_path)
    _write_toml(
        repo,
        builder,
        reviser,
        reviewer,
        require_ticket_review=True,
        auto_revise_ticket=True,
        ticket_max_rounds=0,  # clamped to >= 1
    )
    cfg = load_config(repo)
    assert cfg.ticket_review_max_rounds == 1
    assert cfg.auto_revise_ticket is True
    assert cfg.summaries_path == cfg.state_path / "summaries"


def test_review_and_revise_ticket_passes_after_revision_and_caps_at_max_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviser, reviewer = _write_mock_runners(tmp_path)
    _write_toml(
        repo,
        builder,
        reviser,
        reviewer,
        require_ticket_review=True,
        auto_revise_ticket=False,
        ticket_max_rounds=2,
    )
    cfg = load_config(repo)

    # Case 1: Round 1 REVISE -> reviser edits ticket -> Round 2 PASS -> CLI --revise --ready promotes to ready
    t1 = create_task(cfg.tasks_path, "Tighten scope task", body=_TWO_PART_GOOD_BODY)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "require_revised_marker")
    monkeypatch.setenv("MOCK_REVISE_MODE", "fix")

    rc = cli.main(["--project", str(repo), "task", "review", t1.id, "--revise", "--ready"])
    assert rc == 0
    st1 = load_state(cfg.state_path, t1.id)
    assert st1.status == "ready"
    assert st1.ticket_review == "pass"
    assert st1.ticket_findings == []
    assert "REVISED-OK" in parse_task_file(t1.path).body
    events = [
        json.loads(line)
        for line in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert sum(1 for e in events if e.get("kind") == "ticket_review.revise" and e.get("task") == t1.id) == 1

    # Case 2: Always REVISE -> caps after ticket_max_rounds (2) and keeps findings on state
    t2 = create_task(cfg.tasks_path, "Stubborn ticket", body=_TWO_PART_GOOD_BODY)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "always_revise")
    monkeypatch.setenv("MOCK_REVISE_MODE", "append")

    passed, findings, _ = review_and_revise_ticket(cfg, t2, auto_revise=True)
    assert passed is False
    assert any("still too broad" in f for f in findings)
    st2 = load_state(cfg.state_path, t2.id)
    assert st2.ticket_review == "revise"
    assert st2.ticket_findings == findings
    events = [
        json.loads(line)
        for line in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert sum(1 for e in events if e.get("kind") == "ticket_review.revise" and e.get("task") == t2.id) == 2

    # Case 3: No-op reviser stops early after 1 round instead of wasting a duplicate review
    t3 = create_task(cfg.tasks_path, "Blocked reviser ticket", body=_TWO_PART_GOOD_BODY)
    monkeypatch.setenv("MOCK_REVISE_MODE", "noop")
    passed3, findings3, _ = review_and_revise_ticket(cfg, t3, auto_revise=True)
    assert passed3 is False
    assert any("made no changes" in f for f in findings3)
    events3 = [
        json.loads(line)
        for line in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert sum(1 for e in events3 if e.get("kind") == "ticket_review.revise" and e.get("task") == t3.id) == 1


def test_cli_task_new_review_and_ready_with_auto_revise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviser, reviewer = _write_mock_runners(tmp_path)
    _write_toml(
        repo,
        builder,
        reviser,
        reviewer,
        require_ticket_review=True,
        auto_revise_ticket=True,
        ticket_max_rounds=2,
    )
    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_REVIEW_MODE", "require_revised_marker")
    monkeypatch.setenv("MOCK_REVISE_MODE", "fix")

    rc = cli.main(
        ["--project", str(repo), "task", "new", "Auto reviewed", "--body", _TWO_PART_GOOD_BODY, "--review"]
    )
    assert rc == 0
    st1 = load_state(cfg.state_path, "T-001")
    assert st1.status == "draft"
    assert st1.ticket_review == "pass"

    rc2 = cli.main(
        ["--project", str(repo), "task", "new", "Auto ready", "--body", _TWO_PART_GOOD_BODY, "--ready"]
    )
    assert rc2 == 0
    st2 = load_state(cfg.state_path, "T-002")
    assert st2.status == "ready"
    assert st2.ticket_review == "pass"


def test_tick_once_advances_draft_through_review_revise_to_ready_and_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviser, reviewer = _write_mock_runners(tmp_path)
    _write_toml(
        repo,
        builder,
        reviser,
        reviewer,
        require_ticket_review=True,
        auto_revise_ticket=True,
        ticket_max_rounds=2,
    )
    cfg = load_config(repo)
    monkeypatch.setenv("MOCK_BUILD_MODE", "ok")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "require_revised_marker")
    monkeypatch.setenv("MOCK_REVISE_MODE", "fix")

    # T-001 starts as draft, auto-revises to PASS -> ready -> runs -> done
    t1 = create_task(cfg.tasks_path, "Auto flow task", body=_TWO_PART_GOOD_BODY)
    # T-002 starts as draft depending on T-999 (unmet), so tick advances it draft -> ready without running it
    t2 = create_task(cfg.tasks_path, "Waiting on dep", body=_TWO_PART_GOOD_BODY, depends_on=["T-999"])
    assert load_state(cfg.state_path, t1.id).status == "draft"
    assert load_state(cfg.state_path, t2.id).status == "draft"

    ran = tick_once(cfg)
    assert [r.id for r in ran] == [t1.id]
    assert ran[0].status == "done"
    assert ran[0].ticket_review == "pass"
    assert (repo / "app.py").read_text(encoding="utf-8").strip() == "VALUE = 42"

    st2 = load_state(cfg.state_path, t2.id)
    assert st2.status == "ready"
    assert st2.ticket_review == "pass"


def test_pr_summary_written_on_protected_pause_and_updated_on_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    builder, reviser, reviewer = _write_mock_runners(tmp_path)
    _write_toml(repo, builder, reviser, reviewer)
    cfg = load_config(repo)

    # 1. Protected path pause -> PR summary written for needs-human task
    monkeypatch.setenv("MOCK_BUILD_MODE", "protected")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")
    t_prot = create_task(cfg.tasks_path, "Touch protected config", body=_TWO_PART_GOOD_BODY)
    st_prot = run_task(cfg, t_prot)
    assert st_prot.status == "needs-human"

    prot_summary_path = summary_file(cfg.state_path, t_prot.id)
    assert prot_summary_path == cfg.summaries_path / f"{t_prot.id}.md"
    assert prot_summary_path.is_file()
    prot_text = prot_summary_path.read_text(encoding="utf-8")
    for heading in (
        "## Summary",
        "## Verification",
        "## Human review notes",
        "<details><summary>Agent Context</summary>",
        "## Changed files",
        "## Checks run",
        "## Review history",
        "## Metadata",
        "</details>",
    ):
        assert heading in prot_text
    assert "protected_cfg.md" in prot_text
    assert "Landed commit: pending" in prot_text
    assert "python-syntax" in prot_text

    # 2. Normal review-fix-merge -> PR summary updated with landed commit SHA and review history
    monkeypatch.setenv("MOCK_BUILD_MODE", "fix_after_review")
    monkeypatch.setenv("MOCK_REVIEW_MODE", "fix_once")
    t_ok = create_task(cfg.tasks_path, "Update threshold to 42", body=_TWO_PART_GOOD_BODY)
    st_ok = run_task(cfg, t_ok)
    assert st_ok.status == "done"
    assert st_ok.landed_commit

    done_summary_path = cfg.summaries_path / f"{t_ok.id}.md"
    assert done_summary_path.is_file()
    done_text = done_summary_path.read_text(encoding="utf-8")
    assert st_ok.landed_commit in done_text
    assert f"harness revert {t_ok.id}" in done_text
    assert "Round 1: FIX" in done_text
    assert "Round 2: PASS" in done_text
    assert "mock_build:builder-v1" in done_text
    assert "mock_review:reviewer-v1" in done_text
    assert "`app.py`" in done_text
    assert "Status: `done`" in done_text
