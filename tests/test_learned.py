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
    parse_learned_rules,
    resolve_repo_doc,
    splice_learned_block,
)
from harness.ledger import append_entry, append_proposal, fold_ledger, promote_proposal, read_records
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
