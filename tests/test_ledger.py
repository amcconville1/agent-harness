"""Unit and end-to-end tests for PR 3: post-merge ledger, folding, quarantine, and async reflect."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from harness.cli import main as cli_main
from harness.config import HarnessConfig, load_config
from harness.ledger import (
    append_entry,
    append_invalidation,
    append_proposal,
    append_reflection,
    dismissed_proposals,
    fold_ledger,
    problem_index,
    read_records,
    render_summary,
    set_proposal_status,
)
from harness.reflect import (
    _reflect_prompt,
    extract_contrast_digest,
    extract_json_object,
    needs_reflection_signal,
    record_merged_task_ledger,
    reflect_pending,
    rollup_task_telemetry,
    sanitize_feedback_text,
)
from harness.tasks import TaskState


def test_ledger_folding_quarantine_and_dedup_pure(tmp_path: Path) -> None:
    lpath = tmp_path / "ledger.jsonl"
    id1 = append_entry(lpath, {"task_id": "T-001", "dedup_key": "T-001:aaa", "verdict": "regressed", "needs_reflection": True})
    assert id1 == "L-0001"
    # Duplicate dedup_key is ignored
    assert append_entry(lpath, {"task_id": "T-001", "dedup_key": "T-001:aaa", "verdict": "regressed", "needs_reflection": True}) is None
    id2 = append_entry(lpath, {"task_id": "T-002", "dedup_key": "T-002:bbb", "verdict": "regressed", "needs_reflection": True})
    assert id2 == "L-0002"

    append_reflection(lpath, id1, {"problem_key": "cli/help-gap", "title": "Missing CLI help", "rationale": "r1", "observed": "o1"})
    append_reflection(lpath, id2, {"problem_key": "cli/help-gap", "title": "Missing CLI help", "rationale": "r2", "observed": "o2"})

    folded = fold_ledger(read_records(lpath))
    assert folded["problems"]["cli/help-gap"]["hits"] == 2
    assert problem_index(folded) == [("cli/help-gap", "Missing CLI help")]
    assert folded["pending_reflection"] == []

    # Invalidating L-0001 automatically drops hits from 2 to 1 at read time (C7)
    append_invalidation(lpath, id1, "broken eval")
    folded2 = fold_ledger(read_records(lpath))
    assert folded2["entries_by_id"][id1]["invalidated"] is True
    assert folded2["problems"]["cli/help-gap"]["hits"] == 1
    assert "`cli/help-gap` (hits: 1" in render_summary(folded2)


def test_extract_json_and_signals_pure(tmp_path: Path) -> None:
    assert extract_json_object('Here is the result:\n```json\n{"problem_key": "a/b", "title": "t"}\n```\nDone.') == {
        "problem_key": "a/b",
        "title": "t",
    }
    assert extract_json_object('prose {"problem_key": "x/y"} trailing') == {"problem_key": "x/y"}
    assert extract_json_object("no json here") is None

    cfg = HarnessConfig(root=tmp_path, project_name="demo", ledger_enabled=True, ledger_reflect_on_review_rounds=2)
    assert not needs_reflection_signal(cfg, TaskState(id="T-001", review_rounds=1, eval_verdict="neutral"), [])
    assert needs_reflection_signal(cfg, TaskState(id="T-001", review_rounds=2, eval_verdict="neutral"), [])
    # Caught-and-fixed attempt in eval.end still triggers reflection (D6)
    assert needs_reflection_signal(cfg, TaskState(id="T-001", review_rounds=1, eval_verdict="improved"), [{"verdict": "regressed"}])

    # Process rollup uses "unknown" when runner reported no cost (C17)
    ev_path = tmp_path / "events.jsonl"
    ev_path.write_text(
        json.dumps({"kind": "build.end", "task": "T-001", "duration_s": 12.5}) + "\n"
        + json.dumps({"kind": "eval.end", "task": "T-001", "attempt": 1, "suite": "p", "verdict": "regressed", "metrics": {"q": 7}, "commit": "c1", "duration_s": 1.5}) + "\n",
        encoding="utf-8",
    )
    attempts, proc = rollup_task_telemetry(ev_path, TaskState(id="T-001", attempts=1, review_rounds=1, cost_usd=0.0))
    assert len(attempts) == 1 and attempts[0]["verdict"] == "regressed"
    assert proc["wall_s"] == 14.0 and proc["cost_usd"] == "unknown"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_ledger_and_async_reflect_e2e(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")

    (repo / "mock_reflect.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "mode = Path('reflect_mode.txt').read_text(encoding='utf-8').strip()\n"
        "if mode == 'bad':\n"
        "    print('not valid json at all')\n"
        "else:\n"
        "    print('Sure!\\n```json\\n' + json.dumps({'problem_key': 'perf/alloc', 'title': 'Alloc spike', 'rationale': 'r', 'observed': 'o'}) + '\\n```')\n",
        encoding="utf-8",
    )
    (repo / "reflect_mode.txt").write_text("bad", encoding="utf-8")
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\n'
        '[ledger]\nenabled = true\nreflect_on_review_rounds = 2\n'
        '[runners.mock]\nkind = "shell"\n'
        f'command = "{py}"\nargs = ["mock_reflect.py", "{{prompt_file}}"]\n'
        '[tiers.review]\nrunner = "mock"\nmodel = "m2"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    cfg = load_config(repo)
    # Green chore -> recorded with needs_reflection=False (0-LLM)
    st_green = TaskState(id="T-001", attempts=1, review_rounds=1, eval_suite="p", eval_verdict="neutral", executed_by="mock:m1")
    eid1 = record_merged_task_ledger(cfg, st_green, landed_commit="111aaa")
    assert eid1 == "L-0001"

    # Flagged task (review_rounds >= 2) -> needs_reflection=True
    st_flag = TaskState(id="T-002", attempts=2, review_rounds=2, eval_suite="p", eval_verdict="regressed", executed_by="mock:m1")
    eid2 = record_merged_task_ledger(cfg, st_flag, landed_commit="222bbb")
    assert eid2 == "L-0002"

    # Bad reflector output logs reflect.error and leaves flag pending (C10, D7)
    ok_n, err_n = reflect_pending(cfg)
    assert (ok_n, err_n) == (0, 1)
    assert len(fold_ledger(read_records(cfg.resolved_ledger_path))["pending_reflection"]) == 1

    # Valid reflector output appends reflection and clears pending queue
    (repo / "reflect_mode.txt").write_text("good", encoding="utf-8")
    assert cli_main(["--project", str(repo), "ledger", "reflect"]) == 0
    assert "1 reflected, 0 failed" in capsys.readouterr().out
    assert cli_main(["--project", str(repo), "ledger", "list"]) == 0
    assert "perf/alloc" in capsys.readouterr().out
    assert cli_main(["--project", str(repo), "ledger", "invalidate", eid2, "--reason", "noisy"]) == 0
    assert cli_main(["--project", str(repo), "ledger", "summary"]) == 0
    assert "invalidated: 1" in capsys.readouterr().out


def test_needs_reflection_signal_triggers_on_retries_and_human_feedback(tmp_path: Path) -> None:
    cfg = HarnessConfig(root=tmp_path, project_name="demo", ledger_enabled=True, ledger_reflect_on_review_rounds=2)
    # Clean single-attempt, single-review runs stay False
    assert not needs_reflection_signal(cfg, TaskState(id="T-001", attempts=1, review_rounds=1, eval_verdict="neutral"), [])
    assert not needs_reflection_signal(cfg, TaskState(id="T-001", attempts=1, review_rounds=1, eval_verdict="improved"), [{"verdict": "improved"}])
    # Multi-attempt build recovery triggers True
    assert needs_reflection_signal(cfg, TaskState(id="T-001", attempts=2, review_rounds=1, eval_verdict="neutral"), [])
    # Human request-changes feedback triggers True
    assert needs_reflection_signal(cfg, TaskState(id="T-001", attempts=1, review_rounds=1, eval_verdict="improved", human_feedback=["Fix edge case"]), [])
    # Existing eval and review_rounds triggers remain intact
    assert needs_reflection_signal(cfg, TaskState(id="T-001", attempts=1, review_rounds=2, eval_verdict="neutral"), [])
    assert needs_reflection_signal(cfg, TaskState(id="T-001", attempts=1, review_rounds=1, eval_verdict="regressed"), [])
    assert needs_reflection_signal(cfg, TaskState(id="T-001", attempts=1, review_rounds=1, eval_verdict="invalid-eval"), [])
    assert needs_reflection_signal(cfg, TaskState(id="T-001", attempts=1, review_rounds=1, eval_verdict="neutral"), [{"verdict": "invalid-eval"}])


def test_sanitize_and_extract_contrast_digest_pure(tmp_path: Path) -> None:
    # Whitespace normalization, redaction of regexes, assertions/tracebacks, secrets, and max_len truncation
    raw = (
        'Bad   pattern r"^\\d+\\s+foo$" and r\'bar+\' and (?i)baz+;\n'
        "Traceback (most recent call last):\n"
        '  File "a.py", line 9, in f\n'
        "    assert x == 1\n"
        "AssertionError: expected 1 got 2\n"
        "Also assert len(items) > 0; avoid sk-1234567890abcdef ghp_abcdef123456 AIzaSyD123456789 "
        "Bearer eyJhbGciOi.sig token=sec123 api_key=\"topsecret\""
    )
    sanitized = sanitize_feedback_text(raw, max_len=300)
    assert "\n" not in sanitized and "  " not in sanitized
    for leaked in (r'r"^\d+\s+foo$"', "r'bar+'", "(?i)baz+", "Traceback", "AssertionError", "assert len", "sk-123456", "ghp_abcdef", "AIzaSyD", "Bearer eyJ", "sec123", "topsecret"):
        assert leaked not in sanitized
    assert "[redacted]" in sanitized
    assert len(sanitize_feedback_text("word " * 80, max_len=50)) <= 50

    # Missing events.jsonl is tolerated cleanly
    empty_digest = extract_contrast_digest(tmp_path / "missing.jsonl", TaskState(id="T-010", attempts=1, review_rounds=1))
    assert empty_digest == {
        "failed_checks": [],
        "review_blockers": [],
        "human_feedback": [],
        "recovered": {"build_retried": False, "review_retried": False, "human_corrected": False},
    }

    # Populate events.jsonl with corrupt lines, unrelated tasks, checks, reviews, and changes_requested
    ev_path = tmp_path / "events.jsonl"
    lines = [
        "{not valid json",
        '"just a string"',
        json.dumps({"kind": "checks.end", "task": "T-999", "steps": [{"name": "other-check", "ok": False}]}),
        json.dumps({"kind": "checks.end", "task": "T-010", "steps": [{"name": "pytest", "ok": False}, {"name": "lint", "ok": True}]}),
        json.dumps({"kind": "checks.post_rebase", "task": "T-010", "steps": [{"name": "build", "ok": False}, {"name": "pytest", "ok": False}]}),
        json.dumps({"kind": "review.end", "task": "T-010", "passed": True, "findings": ["Should be ignored"]}),
        json.dumps({
            "kind": "review.end",
            "task": "T-010",
            "passed": False,
            "findings": [
                "Handle empty input; assert x == 1",
                "Handle empty input; assert x == 1",
                "Do not leak sk-secret1234",
                "Blocker 3", "Blocker 4", "Blocker 5", "Blocker 6", "Blocker 7 (capped)",
            ],
        }),
        json.dumps({"kind": "task.changes_requested", "task": "T-010", "feedback": "Avoid r\"\\d+\" hardcoding"}),
        json.dumps({"kind": "task.changes_requested", "task": "T-010", "feedback": "Avoid r\"\\d+\" hardcoding"}),
    ]
    ev_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Fallback to task.changes_requested when st.human_feedback is empty
    st_fallback = TaskState(id="T-010", attempts=2, review_rounds=2, human_feedback=[])
    d1 = extract_contrast_digest(ev_path, st_fallback)
    assert d1["failed_checks"] == ["build", "pytest"]
    assert len(d1["review_blockers"]) == 6
    assert d1["review_blockers"][0] == "Handle empty input; [redacted]"
    assert d1["review_blockers"][1] == "Do not leak [redacted]"
    assert "Should be ignored" not in d1["review_blockers"]
    assert d1["human_feedback"] == ["Avoid [redacted] hardcoding"]
    assert d1["recovered"] == {"build_retried": True, "review_retried": True, "human_corrected": True}

    # Explicit st.human_feedback takes precedence and caps at 5 deduplicated items
    st_explicit = TaskState(
        id="T-010",
        attempts=1,
        review_rounds=1,
        human_feedback=["FB 1", "FB 1", "FB 2", "FB 3", "FB 4", "FB 5", "FB 6 (capped)"],
    )
    d2 = extract_contrast_digest(ev_path, st_explicit)
    assert d2["human_feedback"] == ["FB 1", "FB 2", "FB 3", "FB 4", "FB 5"]
    assert d2["recovered"] == {"build_retried": False, "review_retried": False, "human_corrected": True}


def test_dismissed_proposals_helper_pure(tmp_path: Path) -> None:
    lpath = tmp_path / "ledger.jsonl"
    p1 = append_proposal(lpath, {"problem_key": "k/1", "title": "First", "rationale": "r1"})
    p2 = append_proposal(lpath, {"problem_key": "k/2", "title": "Second (open)", "rationale": "r2"})
    p3 = append_proposal(lpath, {"problem_key": "k/3", "title": "Third (promoted)", "rationale": "r3"})
    p4 = append_proposal(lpath, {"problem_key": "k/4", "title": "Fourth", "rationale": "r4"})
    p5 = append_proposal(lpath, {"problem_key": "k/5", "title": "Fifth", "rationale": "r5"})

    set_proposal_status(lpath, p1, "dismissed", reason="too noisy")
    set_proposal_status(lpath, p3, "promoted", task_id="T-050")
    set_proposal_status(lpath, p4, "dismissed", reason="out of scope")
    set_proposal_status(lpath, p5, "dismissed", reason="already fixed")

    folded = fold_ledger(read_records(lpath))
    got = dismissed_proposals(folded, limit=2)
    assert got == [
        {"id": p5, "problem_key": "k/5", "title": "Fifth", "dismiss_reason": "already fixed"},
        {"id": p4, "problem_key": "k/4", "title": "Fourth", "dismiss_reason": "out of scope"},
    ]
    all_dismissed = dismissed_proposals(folded, limit=10)
    assert [d["id"] for d in all_dismissed] == [p5, p4, p1]
    assert p2 not in [d["id"] for d in all_dismissed]
    assert dismissed_proposals(folded, limit=0) == []


def test_reflect_prompt_includes_contrast_and_dismissed_buffer_e2e(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")

    prompts_log = tmp_path / "captured_prompts.jsonl"
    shared_ledger = tmp_path / "shared.jsonl"
    monkeypatch.setenv("HARNESS_SHARED_LEDGER", str(shared_ledger))

    (repo / "mock_reflect.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "prompt = Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        f"with Path({str(prompts_log)!r}).open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'prompt': prompt}) + '\\n')\n"
        "print(json.dumps({'problem_key': 'tests/flaky-setup', 'title': 'Retry friction', 'rationale': 'r', 'observed': 'o'}))\n",
        encoding="utf-8",
    )
    py = sys.executable.replace("\\", "/")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\n'
        '[ledger]\nenabled = true\nreflect_on_review_rounds = 2\n'
        '[runners.mock]\nkind = "shell"\n'
        f'command = "{py}"\nargs = ["mock_reflect.py", "{{prompt_file}}"]\n'
        '[tiers.review]\nrunner = "mock"\nmodel = "m2"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    cfg = load_config(repo)
    cfg.state_path.mkdir(parents=True, exist_ok=True)
    (cfg.state_path / "events.jsonl").write_text(
        "\n".join([
            json.dumps({"kind": "checks.end", "task": "T-020", "steps": [{"name": "pytest", "ok": False}]}),
            json.dumps({"kind": "review.end", "task": "T-020", "passed": False, "findings": ["Strip sk-secret9999 and AssertionError: boom"]}),
        ]) + "\n",
        encoding="utf-8",
    )

    # Seed an older ledger entry without "contrast" plus a dismissed proposal
    old_eid = append_entry(
        cfg.resolved_ledger_path,
        {"task_id": "T-019", "dedup_key": "T-019:old", "verdict": "regressed", "process": {"build_attempts": 1}, "needs_reflection": True},
    )
    assert old_eid == "L-0001"
    pid = append_proposal(cfg.resolved_ledger_path, {"problem_key": "docs/nit", "title": "Add verbose banner", "rationale": "r"})
    set_proposal_status(cfg.resolved_ledger_path, pid, "dismissed", reason="unneeded bloat")

    # Backwards-compatible 3-arg _reflect_prompt call omits dismissed section when empty
    p_compat = _reflect_prompt(cfg, {"id": old_eid, "task_id": "T-019"}, [])
    assert "Previously Dismissed Proposals" not in p_compat

    # Multi-attempt + human_feedback merged task triggers needs_reflection=True with sanitized contrast
    st = TaskState(
        id="T-020",
        attempts=2,
        review_rounds=1,
        eval_verdict="neutral",
        executed_by="mock:m1",
        human_feedback=['Avoid r"\\d+" regexes and Bearer tok_abcd1234 in helper'],
    )
    eid = record_merged_task_ledger(cfg, st, landed_commit="abc123")
    assert eid == "L-0002"
    folded = fold_ledger(read_records(cfg.resolved_ledger_path))
    ent = folded["entries_by_id"][eid]
    assert ent["needs_reflection"] is True
    assert ent["contrast"]["failed_checks"] == ["pytest"]
    assert ent["contrast"]["recovered"] == {"build_retried": True, "review_retried": False, "human_corrected": True}

    ok_n, err_n = reflect_pending(cfg)
    assert (ok_n, err_n) == (2, 0)

    captured = [json.loads(line)["prompt"] for line in prompts_log.read_text(encoding="utf-8").splitlines()]
    assert len(captured) == 2
    old_prompt, new_prompt = captured
    assert "## Previously Dismissed Proposals (Do NOT re-propose)" in old_prompt
    assert "Add verbose banner" in old_prompt and "unneeded bloat" in old_prompt
    assert "## Previously Dismissed Proposals (Do NOT re-propose)" in new_prompt
    assert '"contrast"' in new_prompt and '"failed_checks"' in new_prompt and '"pytest"' in new_prompt
    assert "Avoid [redacted] regexes and [redacted] in helper" in new_prompt
    for leaked in ("sk-secret9999", "AssertionError: boom", r'r"\d+"', "tok_abcd1234"):
        assert leaked not in new_prompt

    # Shared ledger stays strictly structured-only with zero prose
    shared_text = shared_ledger.read_text(encoding="utf-8")
    assert "contrast" not in shared_text
    assert "Avoid" not in shared_text
    assert "human_feedback" not in shared_text
