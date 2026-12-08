"""Unit and end-to-end tests for bounded learned-rules block and human-gated adoption."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from harness.cli import _onboarding_warnings, main as cli_main
from harness.config import ConfigError, load_config
from harness.learned import (
    LEARNED_END,
    LEARNED_START,
    MAX_EDITS_PER_REFLECT,
    MAX_LEARNED_RULES,
    adopt_rule_proposal,
    apply_rule_edits,
    compute_rule_impact,
    parse_learned_rules,
    render_adopted_rules_section,
    resolve_repo_doc,
    splice_learned_block,
)
from harness.ledger import append_entry, append_proposal, append_reflection, fold_ledger, promote_proposal, read_records, render_summary
from harness.reflect import reflect_pending


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_learned_block_parse_splice_and_orphan_guard_pure() -> None:
    prefix = "# House Rules\n\n- Unrelated bullet outside block\n\n"
    suffix = "\n\n## Footer\nKeep this byte-for-byte intact.\n"
    doc = (
        f"{prefix}{LEARNED_START}\n"
        "- Always close file handles\n"
        "  before returning [key:io/leak src:L-0003]\n"
        "- Plain rule without tag\n"
        f"{LEARNED_END}{suffix}"
    )

    rules = parse_learned_rules(doc)
    assert rules == [
        {"text": "Always close file handles before returning", "problem_key": "io/leak", "source_entry_id": "L-0003"},
        {"text": "Plain rule without tag", "problem_key": "", "source_entry_id": ""},
    ]

    spliced = splice_learned_block(doc, rules)
    assert spliced.startswith(prefix + LEARNED_START + "\n")
    assert spliced.endswith(LEARNED_END + suffix)
    assert "- Always close file handles before returning [key:io/leak src:L-0003]" in spliced
    assert "- Plain rule without tag" in spliced
    # Round-trip is idempotent and preserves outside prose byte-for-byte
    assert splice_learned_block(spliced, parse_learned_rules(spliced)) == spliced

    # Absent markers -> appends cleanly at EOF without altering existing bytes
    plain = "# Notes\nSome hand-written text."
    assert parse_learned_rules(plain) == []
    appended = splice_learned_block(plain, [{"text": "New rule", "problem_key": "a/b", "source_entry_id": "L-0001"}])
    assert appended.startswith(plain + "\n\n" + LEARNED_START + "\n")
    assert appended.endswith(f"- New rule [key:a/b src:L-0001]\n{LEARNED_END}\n")

    # Orphan START, orphan END, and inverted markers fail closed with ValueError
    for bad in (
        f"hi\n{LEARNED_START}\n- orphan\n",
        f"hi\n- orphan\n{LEARNED_END}\n",
        f"hi\n{LEARNED_END}\n- inverted\n{LEARNED_START}\n",
    ):
        with pytest.raises(ValueError):
            parse_learned_rules(bad)
        with pytest.raises(ValueError):
            splice_learned_block(bad, [])


def test_apply_rule_edits_dedup_budget_and_cap_pure() -> None:
    base = (
        f"# Guide\n\n{LEARNED_START}\n"
        "- Always run pytest before commit [key:tests/ci src:L-0001]\n"
        "- Keep helpers under 50 lines\n"
        f"{LEARNED_END}\n"
    )

    # Case/whitespace-insensitive dedup + single-line normalization + edit budget
    new_doc, applied, unmatched = apply_rule_edits(
        base,
        [
            {"op": "add", "content": "  always   RUN\npytest before commit  "},
            {"op": "add", "content": "- Avoid   global\n  mutable state"},
            {"op": "add", "content": "Prefer pure functions"},
            {"op": "add", "content": "Over edit budget"},
        ],
        max_rules=MAX_LEARNED_RULES,
        max_edits=MAX_EDITS_PER_REFLECT,
    )
    assert len(applied) == 2
    assert [u["reason"] for u in unmatched] == ["duplicate", "edit_budget"]
    texts = [r["text"] for r in parse_learned_rules(new_doc)]
    assert "Avoid global mutable state" in texts
    assert "Prefer pure functions" in texts
    assert "Over edit budget" not in texts

    # Rule cap rejects overflow add, while replace and delete+add make room
    capped_doc, applied2, unmatched2 = apply_rule_edits(
        base,
        [{"op": "add", "content": "Third rule blocked by cap"}],
        max_rules=2,
        max_edits=2,
    )
    assert capped_doc == base
    assert applied2 == []
    assert unmatched2[0]["reason"] == "rule_cap"

    replaced_doc, applied3, unmatched3 = apply_rule_edits(
        base,
        [{"op": "replace", "anchor": "under 50", "content": "Keep helpers under 40 lines"}],
        max_rules=2,
        max_edits=2,
    )
    assert len(applied3) == 1 and unmatched3 == []
    assert [r["text"] for r in parse_learned_rules(replaced_doc)] == [
        "Always run pytest before commit",
        "Keep helpers under 40 lines",
    ]

    room_doc, applied4, unmatched4 = apply_rule_edits(
        replaced_doc,
        [
            {"op": "delete", "anchor": "run pytest"},
            {"op": "add", "content": "Use atomic writes for state"},
        ],
        max_rules=2,
        max_edits=2,
    )
    assert len(applied4) == 2 and unmatched4 == []
    assert [r["text"] for r in parse_learned_rules(room_doc)] == [
        "Keep helpers under 40 lines",
        "Use atomic writes for state",
    ]


def test_config_learned_doc_containment_and_docs_wiring(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")

    def _write_cfg(learned_doc: str, *, protected: str = '["harness.toml", "AGENTS.md"]', docs: str = '["AGENTS.md"]') -> None:
        (repo / "harness.toml").write_text(
            f'[project]\nname = "demo"\ndocs = {docs}\n'
            f"[protected]\npaths = {protected}\n"
            f"[ledger]\nenabled = true\nlearned_doc = {json.dumps(learned_doc)}\n",
            encoding="utf-8",
        )

    # Reject absolute, drive-anchored, and .. escapes
    for bad in ("/etc/passwd", "../escape.md", "docs/../../escape.md", "C:/escape.md"):
        _write_cfg(bad)
        with pytest.raises(ConfigError):
            load_config(repo)
        with pytest.raises(ValueError):
            resolve_repo_doc(repo, bad)

    # Reject symlink resolving outside repo root
    outside = tmp_path / "outside.md"
    outside.write_text("# outside\n", encoding="utf-8")
    link = repo / "escape_link.md"
    try:
        os.symlink(outside, link)
        _write_cfg("escape_link.md")
        with pytest.raises(ConfigError):
            load_config(repo)
    except OSError:
        # Windows without symlink privilege: exercise the same resolved-target check via monkeypatch
        orig_resolve = Path.resolve
        monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: outside if self.name == "escape_link.md" else orig_resolve(self, *a, **kw))
        _write_cfg("escape_link.md")
        with pytest.raises(ConfigError):
            load_config(repo)
        monkeypatch.undo()

    # Nonexistent standalone learned_doc loads cleanly and is NOT added to cfg.docs yet
    _write_cfg("docs/learned.md")
    cfg_missing = load_config(repo)
    assert cfg_missing.ledger_learned_doc == "docs/learned.md"
    assert cfg_missing.docs == ("AGENTS.md",)
    warnings = _onboarding_warnings(cfg_missing)
    assert any("learned_doc" in w and "protected" in w for w in warnings)
    assert not any("docs/learned.md` not found" in w for w in warnings)

    # Once standalone learned_doc exists, load_config auto-appends (deduped) to cfg.docs
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "learned.md").write_text("# Learned\n", encoding="utf-8")
    cfg_present = load_config(repo)
    assert cfg_present.docs == ("AGENTS.md", "docs/learned.md")

    # Already listed in docs -> not duplicated; covered by protected -> no warning
    _write_cfg("docs/learned.md", protected='["harness.toml", "AGENTS.md", "docs/learned.md"]', docs='["AGENTS.md", "docs/learned.md"]')
    cfg_prot = load_config(repo)
    assert cfg_prot.docs == ("AGENTS.md", "docs/learned.md")
    assert not any("learned_doc" in w for w in _onboarding_warnings(cfg_prot))


def test_rule_proposal_dry_run_and_adopt_e2e(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")

    (repo / "AGENTS.md").write_text("# Agents\nHand-written rules.\n", encoding="utf-8")
    prompts_log = tmp_path / "prompts.jsonl"
    (repo / "mock_reflect.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "prompt = Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        f"with Path({str(prompts_log)!r}).open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'prompt': prompt}) + '\\n')\n"
        "print(json.dumps({\n"
        "    'problem_key': 'io/atomic',\n"
        "    'title': 'Non-atomic state writes',\n"
        "    'rationale': 'Direct write_text risked partial files',\n"
        "    'observed': 'Fixed with _atomic_write',\n"
        "    'rule_edits': [\n"
        "        {'op': 'add', 'content': 'Use _atomic_write for persisted state files', 'rationale': 'prevent partial writes'},\n"
        "        {'op': 'add', 'content': 'Acquire file_lock around read-modify-write', 'rationale': 'avoid races'},\n"
        "        {'op': 'add', 'content': 'Third edit should be capped by reflect'},\n"
        "    ],\n"
        "}))\n",
        encoding="utf-8",
    )
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\ndocs = ["AGENTS.md"]\n'
        '[protected]\npaths = ["harness.toml", "AGENTS.md", "docs/learned.md"]\n'
        '[ledger]\nenabled = true\nlearned_doc = "docs/learned.md"\n'
        '[self_improve]\nmode = "draft"\nmax_depth = 1\n'
        '[runners.mock]\nkind = "shell"\n'
        f'command = "{py}"\nargs = ["mock_reflect.py", "{{prompt_file}}"]\n'
        '[tiers.review]\nrunner = "mock"\nmodel = "m2"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    cfg = load_config(repo)
    assert cfg.docs == ("AGENTS.md",)  # standalone learned_doc does not exist yet
    eid = append_entry(
        cfg.resolved_ledger_path,
        {"task_id": "T-007", "dedup_key": "T-007:aaa", "verdict": "regressed", "needs_reflection": True},
    )
    assert eid == "L-0001"

    # (a) reflect_pending stages a rule proposal without modifying learned_doc even in draft mode
    ok_n, err_n = reflect_pending(cfg)
    assert (ok_n, err_n) == (1, 0)
    assert not (repo / "docs" / "learned.md").exists()
    prompt_seen = json.loads(prompts_log.read_text(encoding="utf-8").splitlines()[0])["prompt"]
    assert "docs/learned.md" in prompt_seen and "(none yet)" in prompt_seen and "rule_edits" in prompt_seen

    folded = fold_ledger(read_records(cfg.resolved_ledger_path))
    assert len(folded["proposals"]) == 1
    prop = folded["proposals"][0]
    assert prop["id"] == "P-0001"
    assert prop["proposal_kind"] == "rule"
    assert prop["status"] == "proposed"
    assert prop["target_doc"] == "docs/learned.md"
    assert prop["source_task_id"] == "T-007"
    assert len(prop["rule_edits"]) == MAX_EDITS_PER_REFLECT

    # Ticket and rule proposals on the same problem_key do not collide
    t_pid = append_proposal(cfg.resolved_ledger_path, {"problem_key": "io/atomic", "title": "Follow-up ticket", "rationale": "r"})
    assert t_pid == "P-0002"
    assert cli_main(["--project", str(repo), "ledger", "proposals"]) == 0
    prop_out = capsys.readouterr().out
    assert "[rule]" in prop_out and "[ticket]" in prop_out

    # (b) promote_proposal rejects the rule proposal cleanly
    with pytest.raises(ValueError, match="adopt"):
        promote_proposal(cfg, "P-0001")

    # (c) CLI dry-run prints unified diff without editing disk or changing status
    assert cli_main(["--project", str(repo), "ledger", "adopt", "P-0001", "--dry-run"]) == 0
    diff_out = capsys.readouterr().out
    assert "+<!-- HARNESS:LEARNED START -->" in diff_out
    assert "Use _atomic_write for persisted state files" in diff_out
    assert not (repo / "docs" / "learned.md").exists()
    assert fold_ledger(read_records(cfg.resolved_ledger_path))["proposals_by_id"]["P-0001"]["status"] == "proposed"

    # (d) CLI adopt creates standalone learned_doc, records rule_adopted, and marks proposal adopted
    assert cli_main(["--project", str(repo), "ledger", "adopt", "P-0001"]) == 0
    adopt_out = capsys.readouterr().out
    assert "2 rule edit(s)" in adopt_out and "docs/learned.md" in adopt_out
    learned_file = repo / "docs" / "learned.md"
    assert learned_file.is_file()
    content = learned_file.read_text(encoding="utf-8")
    assert "[key:io/atomic src:L-0001]" in content
    recs = read_records(cfg.resolved_ledger_path)
    adoptions = [r for r in recs if r.get("kind") == "rule_adopted"]
    assert len(adoptions) == 1
    assert adoptions[0]["proposal_id"] == "P-0001"
    assert adoptions[0]["source_task_id"] == "T-007"
    assert adoptions[0]["target_doc"] == "docs/learned.md"
    assert len(adoptions[0]["applied_edits"]) == 2
    assert fold_ledger(recs)["proposals_by_id"]["P-0001"]["status"] == "adopted"

    # (e) Re-adopting fails cleanly, and adopting a ticket proposal or no-op rule proposal fails cleanly
    with pytest.raises(ValueError, match="already 'adopted'"):
        adopt_rule_proposal(cfg, "P-0001")
    with pytest.raises(ValueError, match="promote"):
        adopt_rule_proposal(cfg, "P-0002")
    p_noop = append_proposal(
        cfg.resolved_ledger_path,
        {
            "proposal_kind": "rule",
            "target_doc": "docs/learned.md",
            "problem_key": "io/noop",
            "title": "Duplicate rule",
            "rationale": "dup",
            "source_entry_id": eid,
            "source_task_id": "T-007",
            "rule_edits": [{"op": "add", "content": "Use _atomic_write for persisted state files"}],
        },
    )
    with pytest.raises(ValueError, match="no applicable"):
        adopt_rule_proposal(cfg, p_noop)
    assert fold_ledger(read_records(cfg.resolved_ledger_path))["proposals_by_id"][p_noop]["status"] == "proposed"

    # (f) Subsequent load_config auto-includes the newly created standalone learned_doc in cfg.docs
    cfg_after = load_config(repo)
    assert cfg_after.docs == ("AGENTS.md", "docs/learned.md")

    # Also verify adopting into an existing doc with hand-written text preserves surrounding text
    p_agents = append_proposal(
        cfg.resolved_ledger_path,
        {
            "proposal_kind": "rule",
            "target_doc": "AGENTS.md",
            "problem_key": "docs/style",
            "title": "Add agents rule",
            "rationale": "keep concise",
            "source_entry_id": eid,
            "source_task_id": "T-007",
            "rule_edits": [{"op": "add", "content": "Keep functions under 50 lines"}],
        },
    )
    res = adopt_rule_proposal(cfg, p_agents)
    assert len(res["applied"]) == 1
    agents_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert agents_text.startswith("# Agents\nHand-written rules.\n\n" + LEARNED_START + "\n")
    assert "- Keep functions under 50 lines [key:docs/style src:L-0001]" in agents_text


def test_compute_rule_impact_disjoint_provenance_pure() -> None:
    records = [
        # Adopted before any valid entries -> zero-entry before window
        {"kind": "rule_adopted", "proposal_id": "P-0000", "problem_key": "init/boot", "source_entry_id": "", "source_task_id": "", "target_doc": "docs/learned.md"},
        {"kind": "entry", "id": "L-0001", "task_id": "T-001", "verdict": "neutral", "process": {"build_attempts": 1, "review_rounds": 2}},
        {"kind": "entry", "id": "L-0002", "task_id": "T-002", "verdict": "regressed", "process": {"build_attempts": 3, "review_rounds": 4}},
        {"kind": "entry", "id": "L-0003", "task_id": "T-099", "verdict": "regressed", "process": {"build_attempts": 9, "review_rounds": 9}},
        {"kind": "invalidation", "target_id": "L-0003", "reason": "broken runner"},
        {"kind": "rule_adopted", "proposal_id": "P-0001", "problem_key": "io/atomic", "source_entry_id": "L-0002", "source_task_id": "T-002", "target_doc": "docs/learned.md"},
        # Re-entry for source_task_id T-002 after adoption MUST be excluded from P-0001's after window
        {"kind": "entry", "id": "L-0004", "task_id": "T-002", "verdict": "regressed", "process": {"build_attempts": 5, "review_rounds": 5}},
        {"kind": "entry", "id": "L-0005", "task_id": "T-003", "verdict": "neutral", "process": {"build_attempts": 1, "review_rounds": 1}},
        {"kind": "entry", "id": "L-0006", "task_id": "T-004", "verdict": "improved", "process": {"build_attempts": 2, "review_rounds": 1}},
        # Invalidated post-adoption entry MUST be excluded from all after windows
        {"kind": "entry", "id": "L-0007", "task_id": "T-005", "verdict": "regressed", "process": {"build_attempts": 8, "review_rounds": 8}},
        {"kind": "invalidation", "target_id": "L-0007", "reason": "flaky check"},
        # Adopted after all entries -> zero-entry after window
        {"kind": "rule_adopted", "proposal_id": "P-0002", "problem_key": "tests/tail", "source_entry_id": "L-0006", "source_task_id": "T-004", "target_doc": "AGENTS.md"},
    ]

    folded = fold_ledger(records)
    assert [e["seq"] for e in folded["entries"]] == [1, 2, 3, 6, 7, 8, 9]
    assert [r["seq"] for r in folded["adopted_rules"]] == [0, 5, 11]

    impacts = compute_rule_impact(folded)
    assert len(impacts) == 3

    # P-0000: 0 before; after includes L-0001, L-0002, L-0004, L-0005, L-0006 (5 valid entries)
    assert impacts[0] == {
        "proposal_id": "P-0000",
        "problem_key": "init/boot",
        "target_doc": "docs/learned.md",
        "source_entry_id": "",
        "n_before": 0,
        "avg_attempts_before": 0.0,
        "avg_reviews_before": 0.0,
        "regressed_before": 0,
        "n_after": 5,
        "avg_attempts_after": 2.4,
        "avg_reviews_after": 2.6,
        "regressed_after": 2,
        "prune_candidate": False,
    }

    # P-0001: before = [L-0001, L-0002] (L-0003 invalidated); after = [L-0005, L-0006] (L-0004 excluded via T-002, L-0007 invalidated)
    assert impacts[1] == {
        "proposal_id": "P-0001",
        "problem_key": "io/atomic",
        "target_doc": "docs/learned.md",
        "source_entry_id": "L-0002",
        "n_before": 2,
        "avg_attempts_before": 2.0,
        "avg_reviews_before": 3.0,
        "regressed_before": 1,
        "n_after": 2,
        "avg_attempts_after": 1.5,
        "avg_reviews_after": 1.0,
        "regressed_after": 0,
        "prune_candidate": False,
    }

    # P-0002: before = 5 valid entries; after = 0 entries -> clean 0.0 averages
    assert impacts[2]["n_before"] == 5
    assert impacts[2]["n_after"] == 0
    assert impacts[2]["avg_attempts_after"] == 0.0
    assert impacts[2]["avg_reviews_after"] == 0.0
    assert impacts[2]["regressed_after"] == 0

    # Direct source_entry_id exclusion even when source_task_id is empty (and empty task_id entries are NOT wrongly excluded)
    synthetic = {
        "entries": [
            {"id": "L-0010", "task_id": "", "seq": 5, "invalidated": False, "verdict": "regressed", "process": {"build_attempts": 9, "review_rounds": 9}},
            {"id": "L-0011", "task_id": "", "seq": 6, "invalidated": False, "verdict": "neutral", "process": {"build_attempts": 1, "review_rounds": 1}},
        ],
        "adopted_rules": [
            {"proposal_id": "P-0010", "problem_key": "edge/id", "source_entry_id": "L-0010", "source_task_id": "", "target_doc": "docs/learned.md", "seq": 2},
        ],
    }
    edge = compute_rule_impact(synthetic)[0]
    assert edge["n_after"] == 1
    assert edge["avg_attempts_after"] == 1.0
    assert edge["regressed_after"] == 0

    assert render_adopted_rules_section([]) == []
    lines = render_adopted_rules_section([impacts[1]])
    assert lines[1] == "## Adopted Rules (Disjoint Before -> After)"
    assert "`P-0001` `io/atomic`" in lines[2]
    assert "n: 2 -> 2, src: L-0002" in lines[2]
    assert "attempts: 2.00 -> 1.50, reviews: 3.00 -> 1.00, regressed: 1 -> 0" in lines[2]


def test_ledger_summary_renders_adopted_rules_disjoint_e2e(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\ndocs = ["AGENTS.md"]\n'
        '[protected]\npaths = ["harness.toml", "AGENTS.md", "docs/learned.md"]\n'
        '[ledger]\nenabled = true\nlearned_doc = "docs/learned.md"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    cfg = load_config(repo)
    lpath = cfg.resolved_ledger_path
    append_entry(lpath, {"task_id": "T-001", "dedup_key": "T-001:a", "verdict": "neutral", "process": {"build_attempts": 1, "review_rounds": 2}})
    src_eid = append_entry(lpath, {"task_id": "T-002", "dedup_key": "T-002:a", "verdict": "regressed", "process": {"build_attempts": 3, "review_rounds": 2}})
    assert src_eid == "L-0002"
    append_reflection(lpath, src_eid, {"problem_key": "io/atomic", "title": "Non-atomic writes", "rationale": "r", "observed": "o"})
    pid = append_proposal(
        lpath,
        {
            "proposal_kind": "rule",
            "target_doc": "docs/learned.md",
            "problem_key": "io/atomic",
            "title": "Use atomic writes",
            "rationale": "prevent partial files",
            "source_entry_id": src_eid,
            "source_task_id": "T-002",
            "rule_edits": [{"op": "add", "content": "Use _atomic_write for persisted state files"}],
        },
    )

    # Before adoption: output omits Adopted Rules section and matches render_summary byte-for-byte
    assert cli_main(["--project", str(repo), "ledger", "summary"]) == 0
    before_out = capsys.readouterr().out
    assert "## Adopted Rules" not in before_out
    assert before_out == render_summary(fold_ledger(read_records(lpath)))

    # Adopt rule proposal, then append a same-task re-entry (excluded), two clean tasks, and one invalidated entry
    assert cli_main(["--project", str(repo), "ledger", "adopt", pid]) == 0
    capsys.readouterr()
    append_entry(lpath, {"task_id": "T-002", "dedup_key": "T-002:b", "verdict": "regressed", "process": {"build_attempts": 5, "review_rounds": 5}})
    append_entry(lpath, {"task_id": "T-003", "dedup_key": "T-003:a", "verdict": "neutral", "process": {"build_attempts": 1, "review_rounds": 1}})
    append_entry(lpath, {"task_id": "T-004", "dedup_key": "T-004:a", "verdict": "improved", "process": {"build_attempts": 1, "review_rounds": 1}})
    inv_eid = append_entry(lpath, {"task_id": "T-005", "dedup_key": "T-005:a", "verdict": "regressed", "process": {"build_attempts": 4, "review_rounds": 4}})
    assert inv_eid is not None
    assert cli_main(["--project", str(repo), "ledger", "invalidate", inv_eid, "--reason", "noisy"]) == 0
    capsys.readouterr()

    assert cli_main(["--project", str(repo), "ledger", "summary"]) == 0
    after_out = capsys.readouterr().out
    assert "## Adopted Rules (Disjoint Before -> After)" in after_out
    assert f"`{pid}` `io/atomic` -> `docs/learned.md` (n: 2 -> 2, src: {src_eid})" in after_out
    assert "attempts: 2.00 -> 1.00, reviews: 2.00 -> 1.00, regressed: 1 -> 0" in after_out
