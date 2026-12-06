"""Tests for plain-English decision cards, `harness inbox`, and `harness task show`."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from harness import cli
from harness.cards import render_decision_card, render_inbox
from harness.git_ops import ensure_worktree
from harness.tasks import (
    Task,
    TaskState,
    create_task,
    render_pr_summary,
    save_pr_summary,
    save_state,
    summary_file,
    task_digest,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")


def test_render_decision_card_draft_and_needs_human_pure(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    state_dir = tmp_path / ".harness"
    tasks_dir.mkdir()

    dep_done = Task(id="T-001", title="Seed config loader", path=tasks_dir / "T-001.md")
    dep_draft = Task(id="T-002", title="Add schema check", path=tasks_dir / "T-002.md")
    draft_path = tasks_dir / "T-003.md"
    draft_path.write_text("# placeholder\n", encoding="utf-8")
    draft_body = (
        "## Summary\n"
        "- First plain-English summary line.\n"
        "* Second plain-English summary line.\n"
        "- Third line omitted in compact card.\n\n"
        "## Done when\n"
        "- [ ] Renders compact decision card.\n"
        "- [ ] Exits 0 when inbox is empty.\n"
    )
    draft_task = Task(
        id="T-003",
        title="Add inbox command",
        brief="CLI UX",
        depends_on=["T-001", "T-002"],
        checks=["pytest -q tests/test_a.py", "pytest -q tests/test_b.py"],
        body=draft_body,
        path=draft_path,
    )
    tasks_by_id = {"T-001": dep_done, "T-002": dep_draft, "T-003": draft_task}
    states_by_id = {
        "T-001": TaskState(id="T-001", status="done"),
        "T-002": TaskState(id="T-002", status="draft"),
    }

    # Draft: unreviewed
    st_unrev = TaskState(id="T-003", status="draft")
    card_unrev = render_decision_card(
        draft_task, st_unrev, state_dir=state_dir, tasks_by_id=tasks_by_id, states_by_id=states_by_id
    )
    assert "Add inbox command [T-003] (draft)" in card_unrev
    assert draft_path.resolve().as_uri() in card_unrev
    assert "First plain-English summary line." in card_unrev
    assert "Second plain-English summary line." in card_unrev
    assert "Third line omitted in compact card." not in card_unrev
    assert "Seed config loader [T-001] (done)" in card_unrev
    assert "Add schema check [T-002] (draft)" in card_unrev
    assert "Checks: 2" in card_unrev
    assert "Ticket review: unreviewed" in card_unrev
    assert "harness task ready T-003" in card_unrev

    # Draft: PASS / stale / REVISE freshness states
    st_pass = TaskState(id="T-003", status="draft", ticket_review="pass", ticket_digest=task_digest(draft_task))
    card_pass = render_decision_card(draft_task, st_pass, state_dir=state_dir)
    assert "Ticket review: PASS" in card_pass
    assert "harness task ready T-003" in card_pass

    st_stale = TaskState(id="T-003", status="draft", ticket_review="pass", ticket_digest="deadbeef00000000")
    card_stale = render_decision_card(draft_task, st_stale, state_dir=state_dir)
    assert "Ticket review: stale" in card_stale
    assert "harness task ready T-003" in card_stale

    st_revise = TaskState(
        id="T-003", status="draft", ticket_review="revise", ticket_findings=["[scope] Tighten done-when"]
    )
    card_revise = render_decision_card(draft_task, st_revise, state_dir=state_dir)
    assert "Ticket review: REVISE" in card_revise
    assert "harness task review T-003" in card_revise

    # Needs-human: fallback to ticket URI when summary does not exist, manual default gate
    nh_path = tasks_dir / "T-004.md"
    nh_path.write_text("# placeholder\n", encoding="utf-8")
    nh_task = Task(
        id="T-004",
        title="Harden merge gate",
        brief="Safety",
        checks=["pytest -q"],
        body="## Summary\n- Protect core config edits.\n\n## Done when\n- [ ] Gate blocks unapproved edits.\n",
        path=nh_path,
    )
    st_manual = TaskState(id="T-004", status="needs-human", gate_reason="")
    card_manual = render_decision_card(nh_task, st_manual, state_dir=state_dir, focus_branch="main")
    assert "Harden merge gate [T-004] (needs-human)" in card_manual
    assert nh_path.resolve().as_uri() in card_manual
    assert "Gate: manual" in card_manual
    assert "Approve will: rebase and fast-forward onto main" in card_manual
    assert "harness task approve T-004" in card_manual
    assert 'harness task request-changes T-004 --feedback "..."' in card_manual

    # Needs-human: summary file link, protected + visual paths, diff stat, [worse] eval delta, PR merge + re-anchor
    sum_path = save_pr_summary(
        state_dir,
        "T-004",
        "# T-004: Harden merge gate\n\n"
        "## Verification\n"
        "- Checks (2/2 passed): `pytest` PASS (1.2s)\n"
        "- Code review: PASS after 1 round(s) by `mock:reviewer`.\n"
        "- Eval (`probe`): not-comparable — total_loc 100 -> 140 (+40, tolerance 10) [worse]\n",
    )
    st_pr_eval = TaskState(
        id="T-004",
        status="needs-human",
        gate_reason="protected",
        protected_paths=["harness/config.py"],
        visual_gate_paths=["ui/shot.png"],
        pr_url="https://github.com/example/repo/pull/42",
        pr_number="42",
        eval_suite="probe",
        eval_verdict="not-comparable",
        eval_summary="total_loc 100 -> 140 (+40, tolerance 10) [worse]",
        human_feedback=["Check edge case"],
        ticket_findings=["[note] Verified scope"],
    )
    card_pr = render_decision_card(
        nh_task,
        st_pr_eval,
        state_dir=state_dir,
        focus_branch="main",
        pr_enabled=True,
        pr_merge_method="squash",
        diff_stat="2 files changed, 45 insertions(+), 3 deletions(-)",
    )
    assert sum_path.resolve().as_uri() in card_pr
    assert "PR: https://github.com/example/repo/pull/42" in card_pr
    assert "Gate: protected" in card_pr
    assert "Protected paths: harness/config.py" in card_pr
    assert "Visual paths: ui/shot.png" in card_pr
    assert "Diff: 2 files changed, 45 insertions(+), 3 deletions(-)" in card_pr
    assert "[worse]" in card_pr
    assert "Approve will: merge PR #42 via squash onto main; re-anchor probe eval baseline" in card_pr

    # Regressed eval local merge re-anchors baseline too
    st_reg = TaskState(
        id="T-004",
        status="needs-human",
        gate_reason="eval",
        eval_suite="probe",
        eval_verdict="regressed",
        eval_summary="score 0.9->0.7 (-0.2)",
    )
    card_reg = render_decision_card(nh_task, st_reg, focus_branch="main")
    assert "Approve will: rebase and fast-forward onto main; re-anchor probe eval baseline" in card_reg
    assert "Eval (probe): regressed — score 0.9->0.7 (-0.2)" in card_reg

    # Escalation & infra: blocked without --force and request-changes / run next commands
    for reason in ("escalation", "infra"):
        st_blk = TaskState(id="T-004", status="needs-human", gate_reason=reason, note="Checks failed")
        card_blk = render_decision_card(nh_task, st_blk, focus_branch="main")
        assert f"Gate: {reason}" in card_blk
        assert "blocked without --force" in card_blk
        assert 'harness task request-changes T-004 --feedback "..."' in card_blk
        assert "harness run T-004" in card_blk
        assert "harness task approve T-004" not in card_blk

    # Full card (`full=True`) includes Brief, both URIs, Done when, checks, ticket_findings, human_feedback
    card_full = render_decision_card(
        nh_task,
        st_pr_eval,
        state_dir=state_dir,
        tasks_by_id=tasks_by_id,
        states_by_id=states_by_id,
        focus_branch="main",
        pr_enabled=True,
        pr_merge_method="squash",
        diff_stat="2 files changed, 45 insertions(+), 3 deletions(-)",
        full=True,
    )
    assert "Brief: Safety" in card_full
    assert f"Ticket: {nh_path.resolve().as_uri()}" in card_full
    assert f"Summary file: {sum_path.resolve().as_uri()}" in card_full
    assert "Done when:" in card_full
    assert "Gate blocks unapproved edits." in card_full
    assert "pytest -q" in card_full
    assert "Human feedback:" in card_full
    assert "Check edge case" in card_full
    assert "Ticket findings:" in card_full
    assert "[note] Verified scope" in card_full

    # Status-appropriate next commands for ready / running / review / parked
    assert "harness run T-004" in render_decision_card(nh_task, TaskState(id="T-004", status="ready"), full=True)
    assert "harness status" in render_decision_card(nh_task, TaskState(id="T-004", status="running"), full=True)
    assert "harness status" in render_decision_card(nh_task, TaskState(id="T-004", status="review"), full=True)
    assert "harness task ready T-004" in render_decision_card(nh_task, TaskState(id="T-004", status="parked"), full=True)


def test_render_inbox_grouping_ordering_and_empty_pure() -> None:
    tasks = [
        Task(id="T-001", title="Done item", brief="Alpha"),
        Task(id="T-002", title="General gate", brief=""),
        Task(id="T-003", title="Beta gate", brief="Beta"),
        Task(id="T-004", title="Alpha gate", brief="Alpha"),
        Task(id="T-005", title="Ready item", brief="Alpha"),
        Task(id="T-006", title="Running item", brief="Beta"),
        Task(id="T-007", title="Review item", brief="Beta"),
        Task(id="T-008", title="Parked item", brief="Beta"),
        Task(id="T-009", title="General draft", brief=""),
        Task(id="T-010", title="Gamma draft", brief="Gamma"),
        Task(id="T-011", title="Alpha draft", brief="Alpha"),
    ]
    states = {
        "T-001": TaskState(id="T-001", status="done"),
        "T-002": TaskState(id="T-002", status="needs-human", gate_reason="protected"),
        "T-003": TaskState(id="T-003", status="needs-human", gate_reason="manual"),
        "T-004": TaskState(id="T-004", status="needs-human", gate_reason="visual"),
        "T-005": TaskState(id="T-005", status="ready"),
        "T-006": TaskState(id="T-006", status="running"),
        "T-007": TaskState(id="T-007", status="review"),
        "T-008": TaskState(id="T-008", status="parked"),
        "T-009": TaskState(id="T-009", status="draft"),
        "T-010": TaskState(id="T-010", status="draft"),
        "T-011": TaskState(id="T-011", status="draft"),
    }

    out = render_inbox(tasks, states)
    # Non-human statuses excluded
    for skipped in ("T-001", "T-005", "T-006", "T-007", "T-008"):
        assert skipped not in out

    # needs-human appears before draft
    nh_pos = out.index("Needs Human")
    dr_pos = out.index("Draft")
    assert nh_pos < dr_pos

    # Within needs-human: first-seen brief order is Beta, Alpha, with General last
    nh_section = out[nh_pos:dr_pos]
    assert nh_section.index("[Beta]") < nh_section.index("[Alpha]") < nh_section.index("[General]")
    assert nh_section.index("Beta gate [T-003]") < nh_section.index("Alpha gate [T-004]") < nh_section.index("General gate [T-002]")

    # Within draft: first-seen brief order is Gamma, Alpha, with General last
    dr_section = out[dr_pos:]
    assert dr_section.index("[Gamma]") < dr_section.index("[Alpha]") < dr_section.index("[General]")
    assert dr_section.index("Gamma draft [T-010]") < dr_section.index("Alpha draft [T-011]") < dr_section.index("General draft [T-009]")

    # Empty inbox when no tasks or only non-human tasks exist
    empty_none = render_inbox([], {})
    assert "empty" in empty_none.lower()
    only_non_human = render_inbox([tasks[0], tasks[4]], {"T-001": states["T-001"], "T-005": states["T-005"]})
    assert "empty" in only_non_human.lower()


def test_cli_inbox_and_task_show_e2e(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    wt_dir = tmp_path / "worktrees"
    (repo / "harness.toml").write_text(
        f'[project]\nname = "demo"\nfocus_branch = "main"\nworktree_dir = "{wt_dir.as_posix()}"\n',
        encoding="utf-8",
    )

    tasks_dir = repo / "tasks"
    state_dir = repo / ".harness"

    t_done = create_task(
        tasks_dir,
        "Base setup",
        brief="Core",
        body="## Summary\n- Base setup done.\n\n## Done when\n- [x] Ready.\n",
    )
    save_state(state_dir, TaskState(id=t_done.id, status="done", landed_commit="abcdef123456"))

    t_gate = create_task(
        tasks_dir,
        "Update protected policy",
        brief="Safety",
        checks=["pytest -q"],
        body="## Summary\n- Tighten merge gate rules.\n\n## Done when\n- [ ] Policy enforced.\n",
    )
    st_gate = TaskState(
        id=t_gate.id,
        status="needs-human",
        branch=f"task/{t_gate.id}",
        gate_reason="protected",
        protected_paths=["harness.toml"],
        review_rounds=1,
        reviewed_by="mock:rev",
    )
    save_state(state_dir, st_gate)
    save_pr_summary(
        state_dir,
        t_gate.id,
        render_pr_summary(
            t_gate,
            st_gate,
            changed_files=["app.py"],
            checks=[{"name": "pytest", "ok": True, "duration_s": 0.4}],
            review_history=[{"round": 1, "passed": True, "findings": []}],
            protected_hits=["harness.toml"],
        ),
    )

    # Create a real worktree commit so `git diff --shortstat` returns a concrete line
    wt, _branch = ensure_worktree(repo, wt_dir, t_gate.id, "main")
    (wt / "app.py").write_text("print('hello')\nprint('world')\n", encoding="utf-8")
    _git(wt, "add", "app.py")
    _git(wt, "commit", "-q", "-m", "feat: add app")

    t_draft = create_task(
        tasks_dir,
        "Draft follow-up",
        brief="CLI",
        depends_on=[t_done.id],
        checks=["pytest -q tests/test_follow.py"],
        body="## Summary\n- Follow-up command polish.\n\n## Done when\n- [ ] Command polished.\n",
    )
    save_state(state_dir, TaskState(id=t_draft.id, status="draft"))

    # `harness inbox`
    assert cli.main(["--project", str(repo), "inbox"]) == 0
    inbox_out = capsys.readouterr().out
    assert f"Depends on: Base setup [{t_done.id}] (done)" in inbox_out
    assert f"\nBase setup [{t_done.id}] (done)\n" not in inbox_out
    assert f"Update protected policy [{t_gate.id}] (needs-human)" in inbox_out
    assert summary_file(state_dir, t_gate.id).resolve().as_uri() in inbox_out
    assert "1 file changed, 2 insertions(+)" in inbox_out
    assert "Approve will: rebase and fast-forward onto main" in inbox_out
    assert f"harness task approve {t_gate.id}" in inbox_out
    assert f"Draft follow-up [{t_draft.id}] (draft)" in inbox_out
    assert t_draft.path.resolve().as_uri() in inbox_out
    assert f"harness task ready {t_draft.id}" in inbox_out
    assert inbox_out.index(t_gate.id) < inbox_out.index(t_draft.id)

    # `harness task show <id>` for needs-human and done
    assert cli.main(["--project", str(repo), "task", "show", t_gate.id]) == 0
    show_gate = capsys.readouterr().out
    assert "Brief: Safety" in show_gate
    assert f"Ticket: {t_gate.path.resolve().as_uri()}" in show_gate
    assert f"Summary file: {summary_file(state_dir, t_gate.id).resolve().as_uri()}" in show_gate
    assert "Policy enforced." in show_gate
    assert "1 file changed, 2 insertions(+)" in show_gate
    assert "Checks (1/1 passed)" in show_gate

    assert cli.main(["--project", str(repo), "task", "show", t_done.id]) == 0
    show_done = capsys.readouterr().out
    assert f"Base setup [{t_done.id}] (done)" in show_done
    assert f"harness revert {t_done.id}" in show_done
    assert "Diff:" not in show_done

    # Broken/non-git worktree directory omits diff cleanly instead of failing
    (wt_dir / t_draft.id).mkdir(parents=True, exist_ok=True)
    assert cli.main(["--project", str(repo), "task", "show", t_draft.id]) == 0
    assert "Diff:" not in capsys.readouterr().out

    # Missing ID exits 1 with exact message
    assert cli.main(["--project", str(repo), "task", "show", "T-999"]) == 1
    missing_out = capsys.readouterr().out
    assert f"Task T-999 not found in {tasks_dir}" in missing_out

    # Empty inbox exits 0 cleanly
    save_state(state_dir, TaskState(id=t_gate.id, status="done"))
    save_state(state_dir, TaskState(id=t_draft.id, status="ready"))
    assert cli.main(["--project", str(repo), "inbox"]) == 0
    empty_out = capsys.readouterr().out
    assert "empty" in empty_out.lower()
