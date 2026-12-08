"""Tests for selective review, Round 2+ incremental diffs/finding cap, and rule prune-candidate hints."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from harness.config import ConfigError, HarnessConfig, load_config
from harness.git_ops import diff_line_count, ensure_worktree, git, head_sha
from harness.learned import (
    LEARNED_END,
    LEARNED_START,
    PRUNE_MIN_AFTER,
    compute_rule_impact,
    learned_prompt_context,
    render_adopted_rules_section,
)
from harness.ledger import append_entry, append_rule_adoption, fold_ledger
from harness.loop import _review_prompt, _run_code_review, _should_skip_review, land_task, run_task
from harness.reflect import _reflect_prompt
from harness.tasks import Task, TaskState, create_task, parse_task_file, task_digest


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.com")
    (path / ".gitignore").write_text(".harness/\n", encoding="utf-8")
    (path / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / "docs").mkdir()
    (path / "docs" / "note.md").write_text("hello\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-m", "init")
    return path


def _write_cfg(
    repo: Path,
    builder: Path,
    reviewer: Path,
    *,
    review_extra: str = "",
    protected: str = '["harness.toml", "AGENTS.md", "protected_*.md"]',
    visual_gate: str = "[]",
) -> HarnessConfig:
    py = sys.executable.replace("\\", "/")
    b = str(builder).replace("\\", "/")
    r = str(reviewer).replace("\\", "/")
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-worktrees"

[protected]
paths = {protected}

[loop]
concurrency = 1
build_max_attempts = 3

[review]
max_rounds = 3
require_different = true
visual_gate_paths = {visual_gate}
{review_extra}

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
name = "ok"
command = '{py} -B -c "print(1)"'
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: harness config")
    return load_config(repo)


def _events(cfg: HarnessConfig) -> list[dict]:
    p = cfg.state_path / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_config_and_task_review_frontmatter_parsing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "harness.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    default_cfg = load_config(repo)
    assert default_cfg.review_skip_below_lines == 0
    assert default_cfg.review_only_paths == ()

    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\n[review]\nskip_below_lines = 12\nonly_paths = ["core/**", "api/*.py"]\n',
        encoding="utf-8",
    )
    cfg = load_config(repo)
    assert cfg.review_skip_below_lines == 12
    assert cfg.review_only_paths == ("core/**", "api/*.py")

    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\n[review]\nskip_below_lines = -5\n',
        encoding="utf-8",
    )
    assert load_config(repo).review_skip_below_lines == 0

    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\n[review]\nonly_paths = "core/**"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="only_paths"):
        load_config(repo)

    tasks_dir = tmp_path / "tasks"
    t_def = create_task(tasks_dir, "Default review")
    t_skip = create_task(tasks_dir, "Skip review", review=" SKIP ")
    t_req = create_task(tasks_dir, "Require review", review="Require")
    assert t_def.review == ""
    assert t_skip.review == "skip"
    assert t_req.review == "require"
    assert task_digest(Task(id="T-1", title="Same")) != task_digest(Task(id="T-1", title="Same", review="skip"))

    with pytest.raises(ValueError, match="invalid review"):
        create_task(tasks_dir, "Bad review", review="sometimes")

    bad_str = tasks_dir / "T-900.md"
    bad_str.write_text('+++\nid = "T-900"\ntitle = "Bad"\nreview = "auto"\n+++\nbody\n', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid review"):
        parse_task_file(bad_str)

    bad_type = tasks_dir / "T-901.md"
    bad_type.write_text('+++\nid = "T-901"\ntitle = "BadType"\nreview = true\n+++\nbody\n', encoding="utf-8")
    with pytest.raises(ValueError, match="review must be"):
        parse_task_file(bad_type)


def test_diff_line_count_text_and_binary(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = ensure_worktree(repo, tmp_path / "wts", "T-001", "main")
    assert diff_line_count(wt, "main") == 0

    (wt / "app.py").write_text("VALUE = 2\nEXTRA = 3\n", encoding="utf-8")
    (wt / "new.txt").write_text("a\nb\nc\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-m", "text changes")
    # app.py: +2/-1 (3 lines), new.txt: +3/-0 (3 lines) -> 6
    assert diff_line_count(wt, "main") == 6

    (wt / "img.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01")
    git(wt, "add", "img.bin")
    git(wt, "commit", "-m", "add binary")
    assert diff_line_count(wt, "main") is None


def test_should_skip_review_matrix_and_safety_invariants(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = ensure_worktree(repo, tmp_path / "wts", "T-001", "main")
    (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")  # +1/-1 = 2 lines
    git(wt, "add", "app.py")
    git(wt, "commit", "-m", "small change")

    base_cfg = HarnessConfig(
        root=repo,
        project_name="demo",
        protected=("protected_*.md",),
        visual_gate_paths=("assets/**",),
    )
    plain = Task(id="T-001", title="Plain")
    assert _should_skip_review(base_cfg, plain, wt, ["app.py"]) == (False, "")

    # skip_below_lines threshold boundary
    cfg_small = HarnessConfig(root=repo, project_name="demo", review_skip_below_lines=2)
    skip, reason = _should_skip_review(cfg_small, plain, wt, ["app.py"])
    assert skip and "diff 2 lines <= skip_below_lines (2)" in reason

    cfg_tight = HarnessConfig(root=repo, project_name="demo", review_skip_below_lines=1)
    assert _should_skip_review(cfg_tight, plain, wt, ["app.py"]) == (False, "")

    # only_paths allowlist
    cfg_only = HarnessConfig(root=repo, project_name="demo", review_only_paths=("src/**",))
    assert _should_skip_review(cfg_only, plain, wt, ["docs/note.md"]) == (True, "outside review.only_paths")
    assert _should_skip_review(cfg_only, plain, wt, ["docs/note.md", "src/core.py"]) == (False, "")

    # task.review == "require" overrides skip_below_lines and only_paths
    req = Task(id="T-001", title="Req", review="require")
    assert _should_skip_review(cfg_small, req, wt, ["app.py"]) == (False, "")
    assert _should_skip_review(cfg_only, req, wt, ["docs/note.md"]) == (False, "")

    # task.review == "skip" skips ordinary files even above threshold
    skip_task = Task(id="T-001", title="Skip", review="skip")
    assert _should_skip_review(cfg_tight, skip_task, wt, ["app.py"]) == (True, "task frontmatter review=skip")

    # Safety invariants: protected, visual_gate_paths, and human_gate NEVER skip (even with review="skip")
    cfg_all_skip = HarnessConfig(
        root=repo,
        project_name="demo",
        protected=("protected_*.md",),
        visual_gate_paths=("assets/**",),
        review_skip_below_lines=100,
        review_only_paths=("src/**",),
    )
    assert _should_skip_review(cfg_all_skip, skip_task, wt, ["protected_cfg.md"]) == (False, "")
    assert _should_skip_review(cfg_all_skip, skip_task, wt, ["assets/hero.png"]) == (False, "")
    gated_skip = Task(id="T-001", title="Gated", review="skip", human_gate="manual")
    assert _should_skip_review(cfg_all_skip, gated_skip, wt, ["app.py"]) == (False, "")

    # Binary diff is NEVER auto-skipped by skip_below_lines
    (wt / "blob.bin").write_bytes(b"\x00\x01\x02\x03")
    git(wt, "add", "blob.bin")
    git(wt, "commit", "-m", "binary")
    assert _should_skip_review(cfg_small, plain, wt, ["app.py", "blob.bin"]) == (False, "")


def test_selective_review_e2e_run_task_and_land_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    review_log = tmp_path / "review_calls.jsonl"
    builder = tmp_path / "builder.py"
    builder.write_text(
        """
import os, subprocess, sys
from pathlib import Path

mode = os.environ.get("TEST_BUILD_TARGET", "small")
if mode == "small":
    Path("app.py").write_text("VALUE = 2\\n", encoding="utf-8")
elif mode == "doc":
    Path("docs/note.md").write_text("updated note\\n", encoding="utf-8")
elif mode == "protected":
    Path("protected_doc.md").write_text("secret\\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-m", f"feat: {mode}"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    reviewer = tmp_path / "reviewer.py"
    reviewer.write_text(
        f"""
import json, sys
from pathlib import Path

prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
with Path({str(review_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"first_line": prompt.splitlines()[0]}}) + "\\n")
print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cfg = _write_cfg(repo, builder, reviewer, review_extra='skip_below_lines = 5\nonly_paths = ["app.py", "protected_*.md"]\n')

    # 1) Small change in app.py -> skipped via skip_below_lines in run_task
    monkeypatch.setenv("TEST_BUILD_TARGET", "small")
    t1 = create_task(cfg.tasks_path, "Small tweak")
    st1 = run_task(cfg, t1)
    assert st1.status == "done"
    assert st1.review_rounds == 0
    assert not review_log.exists()
    ev1 = [e for e in _events(cfg) if e.get("task") == t1.id and e.get("kind") == "review.skipped"]
    assert len(ev1) == 1 and "skip_below_lines" in ev1[0]["reason"] and ev1[0]["files"] == 1

    # 2) Doc change outside only_paths -> skipped via only_paths; same doc with review="require" -> reviewed
    monkeypatch.setenv("TEST_BUILD_TARGET", "doc")
    t2 = create_task(cfg.tasks_path, "Doc edit skipped")
    st2 = run_task(cfg, t2)
    assert st2.status == "done" and st2.review_rounds == 0
    ev2 = [e for e in _events(cfg) if e.get("task") == t2.id and e.get("kind") == "review.skipped"]
    assert len(ev2) == 1 and ev2[0]["reason"] == "outside review.only_paths"

    t3 = create_task(cfg.tasks_path, "Doc edit forced review", review="require")
    (repo / "docs" / "note.md").write_text("reset note\n", encoding="utf-8")
    git(repo, "add", "docs/note.md")
    git(repo, "commit", "-m", "chore: reset note")
    st3 = run_task(cfg, t3)
    assert st3.status == "done" and st3.review_rounds == 1
    assert len(review_log.read_text(encoding="utf-8").splitlines()) == 1

    # 3) Protected path + review="skip" -> STILL reviewed and pauses at protected gate
    monkeypatch.setenv("TEST_BUILD_TARGET", "protected")
    t4 = create_task(cfg.tasks_path, "Protected cannot skip", review="skip")
    st4 = run_task(cfg, t4)
    assert st4.status == "needs-human" and st4.gate_reason == "protected"
    assert st4.review_rounds == 1
    assert len(review_log.read_text(encoding="utf-8").splitlines()) == 2

    # 4) land_task also skips review and logs review.skipped
    t5 = create_task(cfg.tasks_path, "Land small change")
    wt5, branch5 = ensure_worktree(repo, cfg.resolved_worktree_dir, t5.id, cfg.focus_branch)
    (wt5 / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
    git(wt5, "add", "app.py")
    git(wt5, "commit", "-m", "feat: set 99")
    st5 = land_task(cfg, t5)
    assert st5.status == "done" and st5.review_rounds == 0 and st5.branch == branch5
    assert len(review_log.read_text(encoding="utf-8").splitlines()) == 2  # still 2: land_task skipped review
    ev5 = [e for e in _events(cfg) if e.get("task") == t5.id and e.get("kind") == "review.skipped"]
    assert len(ev5) == 1 and "skip_below_lines" in ev5[0]["reason"]


def test_round2_incremental_diff_and_finding_cap_e2e(tmp_path: Path) -> None:
    # Pure unit checks on _review_prompt
    t_unit = Task(id="T-010", title="Fix parser", body="Fix parser edge case.")
    p1 = _review_prompt(t_unit, "+a", 1)
    assert "Review round 1 for task T-010" in p1
    assert "Report at most" not in p1
    assert "Incremental diff since prior review" not in p1

    p2 = _review_prompt(
        t_unit,
        "+b",
        2,
        prior_findings=["[bug] a.py:1 off by one", "[missing-test] t.py:5 add case"],
        incremental_from="1234567890abcdef",
    )
    assert "Review round 2 for task T-010" in p2
    assert "Prior blockers:" in p2
    assert "Report at most 2 blocker(s) — only unresolved prior blockers or direct regressions from the fix." in p2
    assert "Incremental diff since prior review (12345678); inspect worktree files directly if broader context is needed." in p2

    # E2E run_task verifying Round 2 reviewer sees ONLY the Round-2 fix diff (not Round 1 unchanged hunks)
    repo = _init_repo(tmp_path / "repo")
    (repo / "first.py").write_text("FIRST = 0\n", encoding="utf-8")
    (repo / "second.py").write_text("SECOND = 0\n", encoding="utf-8")
    git(repo, "add", "first.py", "second.py")
    git(repo, "commit", "-m", "add first and second")

    prompts_log = tmp_path / "review_prompts.jsonl"
    sha_log = tmp_path / "round1_sha.txt"
    builder = tmp_path / "inc_builder.py"
    builder.write_text(
        f"""
import subprocess, sys
from pathlib import Path

prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
if "Review round 1 findings" not in prompt:
    Path("first.py").write_text("FIRST = 'ROUND1_UNCHANGED_SENTINEL'\\n", encoding="utf-8")
    Path("second.py").write_text("SECOND = 'BUG_V1'\\n", encoding="utf-8")
    subprocess.run(["git", "add", "first.py", "second.py"], check=True)
    subprocess.run(["git", "commit", "-m", "feat: round 1 implementation"], check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    Path({str(sha_log)!r}).write_text(sha, encoding="utf-8")
else:
    Path("second.py").write_text("SECOND = 'FIXED_V2'\\n", encoding="utf-8")
    subprocess.run(["git", "add", "second.py"], check=True)
    subprocess.run(["git", "commit", "-m", "fix: round 2 fix"], check=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    reviewer = tmp_path / "inc_reviewer.py"
    reviewer.write_text(
        f"""
import json, sys
from pathlib import Path

prompt = Path(sys.argv[1]).read_text(encoding="utf-8")
with Path({str(prompts_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"prompt": prompt}}) + "\\n")
if "Review round 1 for task" in prompt:
    print("VERDICT: FIX\\n- [bug] second.py:1 replace BUG_V1\\n- [missing-test] tests/test_second.py:1 add test")
else:
    print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cfg = _write_cfg(repo, builder, reviewer, review_extra="skip_below_lines = 10\n")
    # Force review on Round 1; Round 2 must also NOT be skipped even though Round 2 diff is 2 lines <= 10
    task = create_task(cfg.tasks_path, "Two-file incremental fix", review="require")
    st = run_task(cfg, task)
    assert st.status == "done" and st.review_rounds == 2

    rows = [json.loads(ln)["prompt"] for ln in prompts_log.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    r1_prompt, r2_prompt = rows
    r1_sha = sha_log.read_text(encoding="utf-8").strip()

    assert "ROUND1_UNCHANGED_SENTINEL" in r1_prompt
    assert "BUG_V1" in r1_prompt
    assert "Incremental diff since prior review" not in r1_prompt

    assert "Review round 2 for task" in r2_prompt
    assert "Prior blockers:" in r2_prompt
    assert "Report at most 2 blocker(s)" in r2_prompt
    assert f"Incremental diff since prior review ({r1_sha[:8]})" in r2_prompt
    assert "FIXED_V2" in r2_prompt
    assert "ROUND1_UNCHANGED_SENTINEL" not in r2_prompt  # Round 1 unchanged hunk omitted!

    # Fallback: when since_sha == head_sha(wt), _run_code_review falls back to full diff vs focus_branch
    wt_fb, _ = ensure_worktree(repo, cfg.resolved_worktree_dir, "T-099", cfg.focus_branch)
    (wt_fb / "first.py").write_text("FIRST = 'FALLBACK_SENTINEL'\n", encoding="utf-8")
    git(wt_fb, "add", "first.py")
    git(wt_fb, "commit", "-m", "feat: fallback test")
    same_sha = head_sha(wt_fb)
    outcome, _, _, _ = _run_code_review(
        cfg,
        Task(id="T-099", title="Fallback"),
        TaskState(id="T-099", executed_by="mock_build:builder-v1"),
        wt_fb,
        cfg.tiers["review"],
        2,
        [],
        prior_findings=["[bug] first.py:1 check"],
        since_sha=same_sha,
    )
    assert outcome == "pass"
    fb_prompt = json.loads(prompts_log.read_text(encoding="utf-8").splitlines()[-1])["prompt"]
    assert "FALLBACK_SENTINEL" in fb_prompt
    assert "Incremental diff since prior review" not in fb_prompt
    assert "Report at most 1 blocker(s)" in fb_prompt


def test_prune_candidate_impact_render_and_prompt_context(tmp_path: Path) -> None:
    assert PRUNE_MIN_AFTER == 3
    records = [
        # Adopted at seq 0 -> nb=0 -> never prune_candidate
        {"kind": "rule_adopted", "proposal_id": "P-0000", "problem_key": "boot/zero", "source_entry_id": "", "source_task_id": "", "target_doc": "docs/learned.md"},
        {"kind": "entry", "id": "L-0001", "task_id": "T-001", "verdict": "neutral", "process": {"build_attempts": 1, "review_rounds": 1}},
        {"kind": "entry", "id": "L-0002", "task_id": "T-002", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}},
        # Before: nb=2, avg_att=1.5, avg_rev=1.5, reg=1 (rate 0.5)
        {"kind": "rule_adopted", "proposal_id": "P-0001", "problem_key": "io/stale", "source_entry_id": "L-0002", "source_task_id": "T-002", "target_doc": "docs/learned.md"},
        {"kind": "entry", "id": "L-0003", "task_id": "T-003", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}},
        {"kind": "entry", "id": "L-0004", "task_id": "T-004", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}},
        # Adopted with only 1 post-adoption entry remaining (< PRUNE_MIN_AFTER)
        {"kind": "rule_adopted", "proposal_id": "P-0002", "problem_key": "io/too_new", "source_entry_id": "L-0004", "source_task_id": "T-004", "target_doc": "docs/learned.md"},
        {"kind": "entry", "id": "L-0005", "task_id": "T-005", "verdict": "neutral", "process": {"build_attempts": 2, "review_rounds": 2}},
    ]
    # P-0001 after: [L-0003, L-0004, L-0005] -> na=3, avg_att=2.0>=1.5, avg_rev=2.0>=1.5, reg=2/3 >= 1/2 -> prune_candidate=True!
    impacts = {i["proposal_id"]: i for i in compute_rule_impact(fold_ledger(records))}
    assert impacts["P-0000"]["prune_candidate"] is False
    assert impacts["P-0001"]["prune_candidate"] is True
    assert impacts["P-0002"]["prune_candidate"] is False  # na=1 < 3

    rendered = "\n".join(render_adopted_rules_section(list(impacts.values())))
    for line in rendered.splitlines():
        if "`P-0001`" in line:
            assert line.endswith(" [prune-candidate]")
        elif "`P-0000`" in line or "`P-0002`" in line:
            assert "[prune-candidate]" not in line

    # Improved regression rate (1/3 < 1/2) -> NOT prune_candidate even when attempts/reviews are flat
    improved_recs = [
        {"kind": "entry", "id": "L-0001", "task_id": "T-001", "verdict": "neutral", "process": {"build_attempts": 2, "review_rounds": 2}},
        {"kind": "entry", "id": "L-0002", "task_id": "T-002", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}},
        {"kind": "rule_adopted", "proposal_id": "P-0003", "problem_key": "io/improved", "source_entry_id": "L-0002", "source_task_id": "T-002", "target_doc": "docs/learned.md"},
        {"kind": "entry", "id": "L-0003", "task_id": "T-003", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}},
        {"kind": "entry", "id": "L-0004", "task_id": "T-004", "verdict": "neutral", "process": {"build_attempts": 2, "review_rounds": 2}},
        {"kind": "entry", "id": "L-0005", "task_id": "T-005", "verdict": "neutral", "process": {"build_attempts": 2, "review_rounds": 2}},
    ]
    assert compute_rule_impact(fold_ledger(improved_recs))[0]["prune_candidate"] is False

    # learned_prompt_context: fail-safe on missing ledger & annotates prune candidates accurately
    repo = tmp_path / "lrepo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "learned.md").write_text(
        f"# Learned\n\n{LEARNED_START}\n"
        "- Stale exact rule [key:io/stale src:L-0002]\n"
        "- Newer rule same key [key:io/stale src:L-0005]\n"
        "- Stale key-only rule [key:io/stale]\n"
        "- Too new rule [key:io/too_new src:L-0004]\n"
        f"{LEARNED_END}\n",
        encoding="utf-8",
    )
    cfg_no_ledger = HarnessConfig(root=repo, project_name="demo", ledger_enabled=True, ledger_learned_doc="docs/learned.md")
    ctx_missing = learned_prompt_context(cfg_no_ledger)
    assert "may propose `delete`" in ctx_missing
    assert "- Stale exact rule [key:io/stale src:L-0002]\n" in ctx_missing

    # Populate ledger: L-0002 adoption is stale (3+ flat/worse after), L-0005 adoption (same key) is too new (0 after)
    lpath = cfg_no_ledger.resolved_ledger_path
    append_entry(lpath, {"task_id": "T-001", "dedup_key": "T-001:a", "verdict": "neutral", "process": {"build_attempts": 1, "review_rounds": 1}})
    append_entry(lpath, {"task_id": "T-002", "dedup_key": "T-002:a", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}})
    append_rule_adoption(lpath, {"proposal_id": "P-0001", "problem_key": "io/stale", "source_entry_id": "L-0002", "source_task_id": "T-002", "target_doc": "docs/learned.md"})
    append_entry(lpath, {"task_id": "T-003", "dedup_key": "T-003:a", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}})
    append_entry(lpath, {"task_id": "T-004", "dedup_key": "T-004:a", "verdict": "regressed", "process": {"build_attempts": 2, "review_rounds": 2}})
    append_rule_adoption(lpath, {"proposal_id": "P-0002", "problem_key": "io/too_new", "source_entry_id": "L-0004", "source_task_id": "T-004", "target_doc": "docs/learned.md"})
    append_entry(lpath, {"task_id": "T-005", "dedup_key": "T-005:a", "verdict": "neutral", "process": {"build_attempts": 2, "review_rounds": 2}})
    append_rule_adoption(lpath, {"proposal_id": "P-0003", "problem_key": "io/stale", "source_entry_id": "L-0005", "source_task_id": "T-005", "target_doc": "docs/learned.md"})

    ctx = learned_prompt_context(cfg_no_ledger)
    assert "- Stale exact rule [key:io/stale src:L-0002] [prune-candidate]" in ctx
    assert "- Newer rule same key [key:io/stale src:L-0005]\n" in ctx  # exact (pk, src) avoids false flag!
    assert "- Stale key-only rule [key:io/stale] [prune-candidate]" in ctx
    assert "- Too new rule [key:io/too_new src:L-0004]\n" in ctx

    # Also wired into _reflect_prompt cleanly
    rp = _reflect_prompt(cfg_no_ledger, {"id": "L-0005", "task_id": "T-005"}, [])
    assert "- Stale exact rule [key:io/stale src:L-0002] [prune-candidate]" in rp
    assert "may propose `delete`" in rp
