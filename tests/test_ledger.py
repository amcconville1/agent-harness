"""Unit and end-to-end tests for PR 3: post-merge ledger, folding, quarantine, and async reflect."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from harness.cli import main as cli_main
from harness.config import HarnessConfig, load_config
from harness.ledger import append_entry, append_invalidation, append_reflection, fold_ledger, problem_index, read_records, render_summary
from harness.reflect import extract_json_object, needs_reflection_signal, record_merged_task_ledger, reflect_pending, rollup_task_telemetry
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
