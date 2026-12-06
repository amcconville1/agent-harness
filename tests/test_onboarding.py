"""Fast unit tests for `harness init` and `harness doctor` onboarding checks."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from harness import cli
from harness.eval_gate import save_baseline


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(repo: Path, *, with_commit: bool = True) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    if with_commit:
        (repo / "README.md").write_text("# demo\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-q", "-m", "init")


def test_init_surfaces_detected_runners_and_onboarding_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "runner_available", lambda spec: spec.name == "claude")
    assert cli.main(["init", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "Detected runners: claude" in out
    assert "Not a git repository" in out
    assert "Configured doc `AGENTS.md` not found" in out
    assert "Tier `[tiers.build]` uses runner `gemini`" in out
    assert "Tier `[tiers.review]`" not in out


def test_init_detached_head_falls_back_to_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, with_commit=True)
    sha = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-q", "--detach", sha)
    monkeypatch.setattr(cli, "runner_available", lambda _spec: True)
    assert cli.main(["init", str(tmp_path)]) == 0
    cfg_text = (tmp_path / "harness.toml").read_text(encoding="utf-8")
    assert 'focus_branch = "main"' in cfg_text


def test_doctor_warns_on_onboarding_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_git_repo(tmp_path, with_commit=False)
    (tmp_path / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\ndocs = ["AGENTS.md"]\n\n'
        "[review]\nrequire_different = true\n\n"
        "[eval]\nenabled = true\n\n"
        '[runners.mock]\nkind = "shell"\ncommand = ' + json.dumps(sys.executable) + "\n\n"
        '[tiers.build]\nrunner = "mock"\nmodel = "same"\n\n'
        '[tiers.review]\nrunner = "mock"\nmodel = "same"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "runner_available", lambda spec: spec.name == "mock")
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 0
    out = capsys.readouterr().out
    assert "Focus branch `main` does not exist yet" in out
    assert "State dir `.harness/` is not gitignored" in out
    assert "Configured doc `AGENTS.md` not found" in out
    assert "require_different = true" in out
    assert "no `[[evals]]` entry sets `inline = true`" in out

    # Adding an inline eval without a baseline shifts to missing-baseline warning
    with (tmp_path / "harness.toml").open("a", encoding="utf-8") as fh:
        fh.write(
            '\n[[evals]]\nname = "probe"\ninline = true\ncommand = "python probe.py"\n'
            '[evals.metrics]\nscore = { direction = "higher", tolerance = 0.0 }\n'
        )
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 0
    out2 = capsys.readouterr().out
    assert "Inline eval `probe` has no baseline yet" in out2


def test_doctor_clean_when_repo_is_properly_onboarded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_git_repo(tmp_path, with_commit=True)
    # `.harness/` in .gitignore must match even before `.harness` exists on disk
    (tmp_path / ".gitignore").write_text(".harness/\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (tmp_path / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\ndocs = ["AGENTS.md"]\n\n'
        "[review]\nrequire_different = true\n\n"
        "[eval]\nenabled = true\n\n"
        '[runners.mock]\nkind = "shell"\ncommand = ' + json.dumps(sys.executable) + "\n\n"
        '[tiers.build]\nrunner = "mock"\nmodel = "model-a"\n\n'
        '[tiers.review]\nrunner = "mock"\nmodel = "model-b"\n\n'
        '[[evals]]\nname = "probe"\ninline = true\ncommand = "python probe.py"\n'
        '[evals.metrics]\nscore = { direction = "higher", tolerance = 0.0 }\n',
        encoding="utf-8",
    )
    # First check `.harness/` gitignore passes before `.harness/` directory exists
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 0
    pre_out = capsys.readouterr().out
    assert "is not gitignored" not in pre_out
    assert "Inline eval `probe` has no baseline yet" in pre_out

    # Save baseline -> zero setup warnings
    save_baseline(tmp_path / ".harness", "probe", _git(tmp_path, "rev-parse", "HEAD"), {"score": 1.0})
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 0
    out = capsys.readouterr().out
    assert "Setup warnings:" not in out


def test_doctor_warns_on_stale_inline_eval_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_git_repo(tmp_path, with_commit=True)
    toml = (
        '[project]\nname = "demo"\nfocus_branch = "main"\n[eval]\nenabled = true\n'
        '[[evals]]\nname = "probe"\ninline = true\ncommand = "python probe.py"\n'
        '[evals.metrics]\nscore = { direction = "higher", tolerance = 0.0 }\n'
    )
    (tmp_path / "harness.toml").write_text(toml, encoding="utf-8")
    ancestor = _git(tmp_path, "rev-parse", "HEAD")
    # A commit that was on main until main was reset, as after a squash merge
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "squashed away")
    stale = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "reset", "-q", "--hard", ancestor)
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "squash merge")

    def doctor(commit: str) -> str:
        save_baseline(tmp_path / ".harness", "probe", commit, {"score": 1.0})
        assert cli.main(["--project", str(tmp_path), "doctor"]) == 0
        return capsys.readouterr().out

    out = doctor(stale)
    assert out.count("is not an ancestor of `main`") == 1
    assert f"Inline eval `probe` baseline `{stale[:8]}`" in out
    assert "harness eval --suite probe --baseline" in out
    assert "not an ancestor" not in doctor(ancestor)
    assert "not an ancestor" not in doctor("")

    # Missing focus branch gets its own warning, not a stale-baseline one
    (tmp_path / "harness.toml").write_text(toml.replace('"main"', '"trunk"'), encoding="utf-8")
    out = doctor(stale)
    assert "Focus branch `trunk` does not exist yet" in out and "not an ancestor" not in out


def test_doctor_skips_gitignore_warning_for_external_state_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo, with_commit=True)
    ext_state = (tmp_path / "external-state").resolve()
    (repo / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (repo / "harness.toml").write_text(
        f'[project]\nname = "demo"\nfocus_branch = "main"\nstate_dir = {json.dumps(str(ext_state))}\ndocs = ["AGENTS.md"]\n\n'
        f'[runners.mock]\nkind = "shell"\ncommand = {json.dumps(sys.executable)}\n\n'
        '[tiers.build]\nrunner = "mock"\nmodel = "a"\n\n'
        '[tiers.review]\nrunner = "mock"\nmodel = "b"\n',
        encoding="utf-8",
    )
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    out = capsys.readouterr().out
    assert "Setup warnings:" not in out


def test_doctor_warns_when_build_tier_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_git_repo(tmp_path, with_commit=True)
    (tmp_path / ".gitignore").write_text(".harness/\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (tmp_path / "harness.toml").write_text(
        '[project]\nname = "demo"\nfocus_branch = "main"\ndocs = ["AGENTS.md"]\n',
        encoding="utf-8",
    )
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 0
    out = capsys.readouterr().out
    assert "Missing `[tiers.build]`" in out
