"""Unit and end-to-end tests for tier alternating strategy, quota failover, and cooldowns."""

from __future__ import annotations

from dataclasses import fields
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

from harness import cli
from harness.config import ConfigError, HarnessConfig, RunnerSpec, TierTarget, load_config
from harness.git_ops import git
from harness.ledger import append_entry, fold_ledger, read_records
from harness.loop import run_task
from harness.reflect import reflect_pending
from harness.routing import (
    COOLDOWNS_FILE,
    clear_cooldown,
    is_quota_error,
    load_cooldowns,
    ordered_candidates,
    parse_reset_until,
    record_cooldown,
    run_tier,
)
from harness.runners import RunResult
from harness.tasks import create_task
from harness.ticket_review import review_and_revise_ticket, review_ticket


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.com")
    (path / ".gitignore").write_text(".harness/\n", encoding="utf-8")
    (path / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-m", "init")
    return path


def _write_agent_script(path: Path) -> Path:
    """Single parameterized mock CLI supporting build/review/ticket-review/revise/reflect and quota modes."""
    path.write_text(
        """
import json, os, subprocess, sys
from pathlib import Path

role = sys.argv[1]
model = sys.argv[2]
prompt_path = Path(sys.argv[3])
prompt = prompt_path.read_text(encoding="utf-8")

quota_set = {x.strip() for x in os.environ.get("MOCK_QUOTA_MODELS", "").split(",") if x.strip()}
if model in quota_set:
    print("You've hit your 5-hour limit · resets 1:50pm (UTC)")
    sys.exit(1)

if role == "build":
    first_line = prompt.splitlines()[0] if prompt else ""
    Path("app.py").write_text(f"VALUE = 42  # {model} | {first_line}\\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], check=True)
    st = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if st.returncode != 0:
        subprocess.run(["git", "commit", "-m", f"feat: build by {model}"], check=True)
    else:
        subprocess.run(["git", "commit", "--allow-empty", "-m", f"chore: rebuild by {model}"], check=True)
    print(f"built by {model}")
elif role == "review":
    if "Pre-build ticket review" in prompt:
        if "NEEDS-FIX-MARKER" in prompt:
            print("VERDICT: REVISE\\n- [scope] remove NEEDS-FIX-MARKER")
        else:
            print("VERDICT: PASS")
    else:
        print("VERDICT: PASS")
elif role == "revise":
    tpath = Path("tasks/T-001.md")
    text = tpath.read_text(encoding="utf-8").replace("NEEDS-FIX-MARKER", "FIXED-SCOPE")
    tpath.write_text(text, encoding="utf-8")
    print(f"revised by {model}")
elif role == "reflect":
    print(json.dumps({"problem_key": "ops/quota", "title": "Quota hit", "rationale": "r", "observed": model}))
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return path


def test_config_tier_fallbacks_and_strategy_validation(tmp_path: Path) -> None:
    assert len(fields(HarnessConfig)) == 42

    def _load(tiers_toml: str) -> HarnessConfig:
        (tmp_path / "harness.toml").write_text(
            '[project]\nname = "demo"\n\n'
            '[runners.r1]\nkind = "shell"\ncommand = "python"\n'
            '[runners.r2]\nkind = "shell"\ncommand = "python"\n\n'
            + tiers_toml,
            encoding="utf-8",
        )
        return load_config(tmp_path)

    cfg = _load(
        '[tiers.build]\nrunner = "r1"\nmodel = "m1"\nstrategy = "alternate"\n'
        'fallbacks = [\n'
        '  { runner = "r1", model = "m1" },\n'
        '  { runner = "r2", model = "m2" },\n'
        '  { runner = "r2", model = "m2" },\n'
        ']\n'
        '[tiers.fast]\nrunner = "r1"\nmodel = "m3"\n'
    )
    build_t = cfg.tiers["build"]
    assert build_t.strategy == "alternate"
    assert build_t.candidates == (TierTarget("r1", "m1"), TierTarget("r2", "m2"))
    assert cfg.tiers["fast"].strategy == "fallback"
    assert cfg.tiers["fast"].fallbacks == ()
    assert cfg.tiers["fast"].candidates == (TierTarget("r1", "m3"),)

    for bad_toml in (
        '[tiers.build]\nrunner = "r1"\nmodel = "m1"\nstrategy = "round_robin"\n',
        '[tiers.build]\nrunner = "r1"\nmodel = "m1"\nstrategy = 42\n',
        '[tiers.build]\nrunner = "r1"\nmodel = "m1"\nfallbacks = "not-a-list"\n',
        '[tiers.build]\nrunner = "r1"\nmodel = "m1"\nfallbacks = ["bad"]\n',
        '[tiers.build]\nrunner = "r1"\nmodel = "m1"\nfallbacks = [{ runner = "r2" }]\n',
        '[tiers.build]\nrunner = "r1"\nmodel = "m1"\nfallbacks = [{ runner = "ghost", model = "m2" }]\n',
    ):
        with pytest.raises(ConfigError):
            _load(bad_toml)


def test_quota_detection_and_reset_parsing_pure() -> None:
    def _res(ok: bool = False, rc: int = 1, out: str = "", err: str = "", timed_out: bool = False) -> RunResult:
        return RunResult(ok=ok, exit_code=rc, stdout=out, stderr=err, duration_s=1.0, runner="r", model="m", timed_out=timed_out)

    for msg in (
        "You've hit your 5-hour limit · resets 1:50pm (America/Los_Angeles)",
        "Error: HTTP 429 Too Many Requests",
        "status: RESOURCE_EXHAUSTED",
        "Monthly usage limit reached",
        "api returned overloaded_error",
        "rate_limit_exceeded: retry later",
        "quota exceeded for project",
        "insufficient_quota",
        "Your credit balance is too low",
        "You are out of extra usage",
    ):
        assert is_quota_error(_res(err=msg)) is True
        assert is_quota_error(_res(out=msg)) is True

    # False-positive guards
    assert is_quota_error(_res(err="AssertionError: expected 42 got 41\nFAILED tests/test_app.py")) is False
    assert is_quota_error(_res(rc=127, err="HTTP 429 command not found")) is False
    assert is_quota_error(_res(timed_out=True, err="rate limit exceeded")) is False
    assert is_quota_error(_res(ok=True, rc=0, out="fixed HTTP 429 retry handling")) is False
    assert is_quota_error(_res(out="HTTP 429" + ("x" * 1200))) is False

    now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
    # Wall-clock same day + next-day rollover
    assert parse_reset_until("hit your 5-hour limit · resets 1:50pm (UTC)", now=now) == datetime(2026, 12, 6, 13, 50, tzinfo=timezone.utc)
    later = datetime(2026, 12, 6, 14, 0, 0, tzinfo=timezone.utc)
    assert parse_reset_until("resets at 1:50pm (UTC)", now=later) == datetime(2026, 12, 7, 13, 50, tzinfo=timezone.utc)

    # Unknown / missing TZ falls back cleanly without crashing
    tz_fallback = parse_reset_until("resets 1:50pm (Invalid/Zone)", now=now)
    assert tz_fallback.tzinfo == timezone.utc
    assert now + timedelta(seconds=60) <= tz_fallback <= now + timedelta(hours=24)

    # Relative durations + clamping
    assert parse_reset_until("retry in 15 minutes", now=now) == now + timedelta(minutes=15)
    assert parse_reset_until("retry in 2 hours", now=now) == now + timedelta(hours=2)
    assert parse_reset_until("retry in 5s", now=now) == now + timedelta(seconds=60)
    assert parse_reset_until("retry in 48 hours", now=now) == now + timedelta(hours=24)

    # ISO-8601 UTC + default 30m
    assert parse_reset_until("resets at 2026-12-06T12:30:00Z", now=now) == datetime(2026, 12, 6, 12, 30, tzinfo=timezone.utc)
    assert parse_reset_until("rate limit reached (no reset hint)", now=now) == now + timedelta(seconds=1800)


def test_cooldown_persistence_and_expiry_pure(tmp_path: Path) -> None:
    state_dir = tmp_path / ".harness"
    cd_path = state_dir / COOLDOWNS_FILE
    now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

    # Missing file returns {} and does not create cooldowns.json
    assert load_cooldowns(state_dir, now=now) == {}
    clear_cooldown(state_dir, "r1", "m1", now=now)
    assert not cd_path.exists()

    # Record active + expired -> load returns only active; next write prunes expired
    t_active = now + timedelta(minutes=20)
    t_expired = now - timedelta(minutes=5)
    record_cooldown(state_dir, "r1", "m1", t_expired, now=now - timedelta(minutes=10))
    record_cooldown(state_dir, "r2", "m2", t_active, now=now)
    assert cd_path.is_file()
    raw = json.loads(cd_path.read_text(encoding="utf-8"))
    assert list(raw.keys()) == ["r2:m2"]
    assert load_cooldowns(state_dir, now=now) == {"r2:m2": t_active}
    assert load_cooldowns(state_dir, now=t_active) == {}

    # Clear removes entry
    clear_cooldown(state_dir, "r2", "m2", now=now)
    assert load_cooldowns(state_dir, now=now) == {}

    # Corrupt JSON recovery
    cd_path.write_text("{corrupt json", encoding="utf-8")
    assert load_cooldowns(state_dir, now=now) == {}
    record_cooldown(state_dir, "r1", "m1", t_active, now=now)
    assert load_cooldowns(state_dir, now=now) == {"r1:m1": t_active}


def test_ordered_candidates_alternate_and_exclude_pure(tmp_path: Path) -> None:
    a, b = TierTarget("r1", "m1"), TierTarget("r2", "m2")
    fb_tier = TierTarget("r1", "m1", strategy="fallback", fallbacks=(b,))
    alt_tier = TierTarget("r1", "m1", strategy="alternate", fallbacks=(b,))

    assert ordered_candidates(fb_tier, task_id="T-001") == [a, b]
    assert ordered_candidates(fb_tier, task_id="T-002") == [a, b]
    assert ordered_candidates(alt_tier, task_id="T-001") == [a, b]
    assert ordered_candidates(alt_tier, task_id="T-002") == [b, a]
    assert ordered_candidates(alt_tier, task_id="T-003") == [a, b]
    assert ordered_candidates(alt_tier, task_id="") == [a, b]
    assert ordered_candidates(alt_tier, task_id="no-digits") in ([a, b], [b, a])

    assert ordered_candidates(alt_tier, task_id="T-001", exclude=("r1", "m1")) == [b]
    assert ordered_candidates(TierTarget("r1", "m1"), task_id="T-001", exclude=("r1", "m1")) == []

    # Direct run_tier checks: empty eligible, soonest-expiry probe, non-quota no-failover, cost summing
    cfg = HarnessConfig(
        root=tmp_path,
        project_name="demo",
        runners={"r1": RunnerSpec("r1", "shell", "python"), "r2": RunnerSpec("r2", "shell", "python")},
        tiers={"build": fb_tier},
    )
    calls: list[tuple[str, str]] = []

    def _fail_if_called(*_a, **_kw) -> RunResult:
        raise AssertionError("should not invoke CLI")

    no_cand = run_tier(cfg, a, "p", tmp_path, exclude=("r1", "m1"), invoke=_fail_if_called)
    assert not no_cand.ok and not is_quota_error(no_cand)

    # Non-quota error returns immediately without failover or cooldown
    def _non_quota(spec, model, *_a, **_kw) -> RunResult:
        calls.append((spec.name, model))
        return RunResult(False, 1, "", "SyntaxError: bad code", 0.5, spec.name, model, cost_usd=0.02)

    res_nq = run_tier(cfg, fb_tier, "p", tmp_path, task_id="T-001", invoke=_non_quota)
    assert not res_nq.ok and calls == [("r1", "m1")]
    assert not (cfg.state_path / COOLDOWNS_FILE).exists()

    # Quota failover sums cost_usd across attempts
    calls.clear()

    def _quota_then_ok(spec, model, *_a, **_kw) -> RunResult:
        calls.append((spec.name, model))
        if model == "m1":
            return RunResult(False, 1, "", "HTTP 429 in 10 minutes", 0.2, spec.name, model, cost_usd=0.01)
        return RunResult(True, 0, "ok", "", 0.3, spec.name, model, cost_usd=0.04)

    res_ok = run_tier(cfg, fb_tier, "p", tmp_path, task_id="T-001", invoke=_quota_then_ok)
    assert res_ok.ok and res_ok.model == "m2" and res_ok.cost_usd == pytest.approx(0.05)
    assert calls == [("r1", "m1"), ("r2", "m2")]

    # When all candidates are cooled down, probe only the single soonest-expiring candidate
    now = datetime.now(timezone.utc)
    record_cooldown(cfg.state_path, "r1", "m1", now + timedelta(minutes=30), now=now)
    record_cooldown(cfg.state_path, "r2", "m2", now + timedelta(minutes=5), now=now)
    calls.clear()

    def _always_quota(spec, model, *_a, **_kw) -> RunResult:
        calls.append((spec.name, model))
        return RunResult(False, 1, "", "HTTP 429 in 5 minutes", 0.1, spec.name, model)

    res_probe = run_tier(cfg, fb_tier, "p", tmp_path, task_id="T-001", invoke=_always_quota)
    assert not res_probe.ok and calls == [("r2", "m2")]


def test_loop_failover_alternate_and_require_different_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path / "repo")
    script = _write_agent_script(tmp_path / "mock_agent.py")
    py, sc = sys.executable.replace("\\", "/"), str(script).replace("\\", "/")

    def _write_cfg(tiers_toml: str, *, extra_runners: str = "") -> HarnessConfig:
        (repo / "harness.toml").write_text(
            f"""
[project]
name = "demo"
focus_branch = "main"
worktree_dir = "../demo-wt"

[loop]
build_max_attempts = 3

[review]
max_rounds = 2
require_different = true

[runners.b_a]
kind = "shell"
command = "{py}"
args = ["{sc}", "build", "{{model}}", "{{prompt_file}}"]

[runners.b_b]
kind = "shell"
command = "{py}"
args = ["{sc}", "build", "{{model}}", "{{prompt_file}}"]

[runners.r_b]
kind = "shell"
command = "{py}"
args = ["{sc}", "review", "{{model}}", "{{prompt_file}}"]

[runners.r_c]
kind = "shell"
command = "{py}"
args = ["{sc}", "review", "{{model}}", "{{prompt_file}}"]
{extra_runners}
{tiers_toml}
""".strip()
            + "\n",
            encoding="utf-8",
        )
        return load_config(repo)

    # (a) Primary builder hits quota -> fails over on attempt 1, logs runner.fallback, writes cooldown, merges
    cfg = _write_cfg(
        '[tiers.build]\nrunner = "b_a"\nmodel = "m_a"\nfallbacks = [{ runner = "b_b", model = "m_b" }]\n'
        '[tiers.review]\nrunner = "r_c"\nmodel = "m_c"\n'
    )
    monkeypatch.setenv("MOCK_QUOTA_MODELS", "m_a")
    t1 = create_task(cfg.tasks_path, "Failover build")
    st1 = run_task(cfg, t1)
    assert st1.status == "done" and st1.attempts == 1
    assert st1.executed_by == "b_b:m_b" and st1.reviewed_by == "r_c:m_c"
    assert "b_a:m_a" in load_cooldowns(cfg.state_path)
    events = [json.loads(ln) for ln in (cfg.state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    fb_ev = next(e for e in events if e["kind"] == "runner.fallback")
    assert fb_ev["task"] == t1.id and fb_ev["from_model"] == "m_a" and fb_ev["to_model"] == "m_b" and fb_ev["reason"] == "quota"

    # (e) harness doctor displays fallbacks/cooldowns and warns on missing fallback runner + uncovered build candidate
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    doc_out = capsys.readouterr().out
    assert "fallbacks: b_b/m_b" in doc_out and "Cooldowns:" in doc_out and "b_a:m_a" in doc_out

    _write_cfg(
        '[tiers.build]\nrunner = "b_a"\nmodel = "m_a"\nfallbacks = [{ runner = "b_b", model = "m_b" }, { runner = "missing_r", model = "m_x" }]\n'
        '[tiers.review]\nrunner = "b_b"\nmodel = "m_b"\n',
        extra_runners='\n[runners.missing_r]\nkind = "shell"\ncommand = "definitely_not_a_real_binary_xyz"\n',
    )
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    doc_warn = capsys.readouterr().out
    assert "missing_r" in doc_warn and "require_different = true" in doc_warn

    # (b) strategy = "alternate" rotates T-002 (fallback) vs T-003 (primary)
    clear_cooldown(cfg.state_path, "b_a", "m_a")
    monkeypatch.delenv("MOCK_QUOTA_MODELS", raising=False)
    cfg_alt = _write_cfg(
        '[tiers.build]\nrunner = "b_a"\nmodel = "m_a"\nstrategy = "alternate"\nfallbacks = [{ runner = "b_b", model = "m_b" }]\n'
        '[tiers.review]\nrunner = "r_c"\nmodel = "m_c"\n'
    )
    t2 = create_task(cfg_alt.tasks_path, "Alt even")
    t3 = create_task(cfg_alt.tasks_path, "Alt odd")
    assert run_task(cfg_alt, t2).executed_by == "b_b:m_b"
    assert run_task(cfg_alt, t3).executed_by == "b_a:m_a"

    # (c) Builder fails over to review's primary -> review excludes it and picks distinct fallback
    cfg_overlap = _write_cfg(
        '[tiers.build]\nrunner = "b_a"\nmodel = "m_a"\nfallbacks = [{ runner = "b_b", model = "m_b" }]\n'
        '[tiers.review]\nrunner = "b_b"\nmodel = "m_b"\nfallbacks = [{ runner = "r_c", model = "m_c" }]\n'
    )
    monkeypatch.setenv("MOCK_QUOTA_MODELS", "m_a")
    t4 = create_task(cfg_overlap.tasks_path, "Cross model failover")
    st4 = run_task(cfg_overlap, t4)
    assert st4.status == "done" and st4.executed_by == "b_b:m_b" and st4.reviewed_by == "r_c:m_c"

    # When review has NO distinct fallback left after build fails over -> pauses cleanly as infra
    cfg_no_rev = _write_cfg(
        '[tiers.build]\nrunner = "b_a"\nmodel = "m_a"\nfallbacks = [{ runner = "b_b", model = "m_b" }]\n'
        '[tiers.review]\nrunner = "b_b"\nmodel = "m_b"\n'
    )
    t5 = create_task(cfg_no_rev.tasks_path, "No distinct reviewer left")
    st5 = run_task(cfg_no_rev, t5)
    assert st5.status == "needs-human" and st5.gate_reason == "infra"

    # Singleton identical build & review still raises ValueError upfront
    cfg_same = _write_cfg('[tiers.build]\nrunner = "b_a"\nmodel = "m_a"\n[tiers.review]\nrunner = "b_a"\nmodel = "m_a"\n')
    with pytest.raises(ValueError, match="different runner or model"):
        run_task(cfg_same, create_task(cfg_same.tasks_path, "Same singleton"))

    # (d) All build candidates capped -> pauses immediately as infra on attempt 1 (no 3 retries)
    monkeypatch.setenv("MOCK_QUOTA_MODELS", "m_a,m_b")
    t6 = create_task(cfg_overlap.tasks_path, "All capped")
    st6 = run_task(cfg_overlap, t6)
    assert st6.status == "needs-human" and st6.gate_reason == "infra" and st6.attempts == 1


def test_ticket_review_and_reflect_failover_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    script = _write_agent_script(tmp_path / "mock_agent.py")
    py, sc = sys.executable.replace("\\", "/"), str(script).replace("\\", "/")
    shared_ledger = tmp_path / "shared.jsonl"
    monkeypatch.setenv("HARNESS_SHARED_LEDGER", str(shared_ledger))

    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo"
focus_branch = "main"

[review]
auto_revise_ticket = true
ticket_max_rounds = 2

[ledger]
enabled = true

[runners.tr_1]
kind = "shell"
command = "{py}"
args = ["{sc}", "review", "{{model}}", "{{prompt_file}}"]

[runners.tr_2]
kind = "shell"
command = "{py}"
args = ["{sc}", "review", "{{model}}", "{{prompt_file}}"]

[runners.rev_1]
kind = "shell"
command = "{py}"
args = ["{sc}", "revise", "{{model}}", "{{prompt_file}}"]

[runners.rev_2]
kind = "shell"
command = "{py}"
args = ["{sc}", "revise", "{{model}}", "{{prompt_file}}"]

[runners.ref_1]
kind = "shell"
command = "{py}"
args = ["{sc}", "reflect", "{{model}}", "{{prompt_file}}"]

[runners.ref_2]
kind = "shell"
command = "{py}"
args = ["{sc}", "reflect", "{{model}}", "{{prompt_file}}"]

[tiers.review]
runner = "tr_1"
model = "tr_m1"
fallbacks = [{{ runner = "tr_2", model = "tr_m2" }}]

[tiers.fast]
runner = "rev_1"
model = "rev_m1"
fallbacks = [{{ runner = "rev_2", model = "rev_m2" }}]

[tiers.eval]
runner = "ref_1"
model = "ref_m1"
fallbacks = [{{ runner = "ref_2", model = "ref_m2" }}]
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-m", "chore: add harness.toml")
    cfg = load_config(repo)

    valid_body = (
        "## Summary\n- Add widget.\n\n## Source\n- Needed.\n\n"
        "## Done when\n- [ ] Widget works.\n\n## Out of scope\n- NEEDS-FIX-MARKER.\n\n"
        "<details><summary>Agent Context</summary>\n\n## Files to read\n- app.py\n\n</details>\n"
    )
    task = create_task(cfg.tasks_path, "Ticket failover test", body=valid_body)

    # Primary ticket reviewer + primary reviser hit quota -> both fail over cleanly
    monkeypatch.setenv("MOCK_QUOTA_MODELS", "tr_m1,rev_m1,ref_m1")
    passed, findings, _ = review_ticket(cfg, task)
    assert not passed and any("NEEDS-FIX-MARKER" in f for f in findings)
    passed2, findings2, _ = review_and_revise_ticket(cfg, task, auto_revise=True)
    assert passed2 and findings2 == []

    # Reflector primary hits quota -> fails over to ref_2:ref_m2 and records actual fallback model
    eid = append_entry(
        cfg.resolved_ledger_path,
        {
            "task_id": "T-001",
            "dedup_key": "T-001:aaa",
            "verdict": "regressed",
            "needs_reflection": True,
            "process": {"builder": "other:m0"},
        },
    )
    assert eid is not None
    ok_n, err_n = reflect_pending(cfg)
    assert (ok_n, err_n) == (1, 0)
    folded = fold_ledger(read_records(cfg.resolved_ledger_path))
    assert folded["entries_by_id"][eid]["reflection"]["model"] == "ref_2:ref_m2"
    shared_rows = [json.loads(ln) for ln in shared_ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert shared_rows[-1]["model"] == "ref_2:ref_m2"
