"""Tests for Mission Control board API and UI ticket review + PR summary features."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.request

import pytest

from harness.board import make_handler
from harness.config import HarnessConfig, load_config
from harness.git_ops import git
from harness.tasks import create_task


_GOOD_BODY = """## Summary
Raise VALUE from 1 to 42 in app.py.

## Source
- Issue #12: update default threshold.

## Done when
- [ ] `app.py` sets `VALUE = 42`.

## Out of scope
- Do not modify README.md.

<details>
<summary>Agent Context</summary>

## Files to read
- `app.py`

## Test plan
- `python -B -c "import app; assert app.VALUE == 42"`
</details>
"""


def _setup_repo(tmp_path: Path, *, require_ticket_review: bool = True) -> HarnessConfig:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    reviewer = tmp_path / "mock_reviewer.py"
    reviewer.write_text(
        """
import os, sys
from pathlib import Path

mode = os.environ.get("MOCK_REVIEW_MODE", "pass")
_ = Path(sys.argv[1]).read_text(encoding="utf-8")
if mode == "revise":
    print("VERDICT: REVISE")
    print("- [already-exists] app.py already defines VALUE; edit in place")
    print("- [testing] add an explicit boundary assertion")
else:
    print("VERDICT: PASS")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    py = sys.executable.replace("\\", "/")
    rev = str(reviewer).replace("\\", "/")
    req = "true" if require_ticket_review else "false"
    (repo / "harness.toml").write_text(
        f"""
[project]
name = "demo-service"
focus_branch = "main"
worktree_dir = "../demo-worktrees"

[review]
max_rounds = 2
require_ticket_review = {req}

[runners.mock_review]
kind = "shell"
command = "{py}"
args = ["{rev}", "{{prompt_file}}"]

[tiers.build]
runner = "mock_review"
model = "builder-v1"

[tiers.review]
runner = "mock_review"
model = "reviewer-v1"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "init")
    return load_config(repo)


@contextmanager
def _serve(cfg: HarnessConfig):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    port = server.server_address[1]
    cfg_port = type(cfg)(**{**cfg.__dict__, "board_port": port})
    server.RequestHandlerClass = make_handler(cfg_port)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        yield port, cfg_port
    finally:
        server.shutdown()
        server.server_close()


def _get_json(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_json(port: int, path: str, payload: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_overview_exposes_require_ticket_review(tmp_path: Path) -> None:
    cfg_on = _setup_repo(tmp_path / "on", require_ticket_review=True)
    with _serve(cfg_on) as (port, _):
        ov = _get_json(port, "/api/overview")
        assert ov["project"]["require_ticket_review"] is True

    cfg_off = _setup_repo(tmp_path / "off", require_ticket_review=False)
    with _serve(cfg_off) as (port, _):
        ov = _get_json(port, "/api/overview")
        assert ov["project"]["require_ticket_review"] is False


def test_diff_includes_pr_summary_when_present_and_empty_when_absent(tmp_path: Path) -> None:
    cfg = _setup_repo(tmp_path, require_ticket_review=False)
    task = create_task(cfg.tasks_path, "Add retry backoff", body=_GOOD_BODY)

    with _serve(cfg) as (port, cfg_port):
        diff_missing = _get_json(port, f"/api/task/{task.id}/diff")
        assert diff_missing["summary"] == ""

        summary_md = (
            "## Summary\n"
            "Updated default threshold to 42.\n\n"
            "## Verification\n"
            "- `pytest -q` passed.\n\n"
            "<details>\n"
            "<summary>Agent Context</summary>\n\n"
            "## Changed files\n"
            "- `app.py`\n"
            "</details>\n"
        )
        summaries_dir = cfg_port.state_path / "summaries"
        summaries_dir.mkdir(parents=True, exist_ok=True)
        (summaries_dir / f"{task.id}.md").write_text(summary_md, encoding="utf-8")

        diff_present = _get_json(port, f"/api/task/{task.id}/diff")
        assert diff_present["summary"] == summary_md


def test_review_ticket_and_ready_gate_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_repo(tmp_path, require_ticket_review=True)

    with _serve(cfg) as (port, _):
        # Creating with ready=True while reviewer returns REVISE saves as draft + returns findings
        monkeypatch.setenv("MOCK_REVIEW_MODE", "revise")
        status, created = _post_json(
            port,
            "/api/task/new",
            {"title": "Raise VALUE", "brief": "Core", "body": _GOOD_BODY, "ready": True},
        )
        assert status == 200
        assert created["ok"] is True
        assert created["status"] == "draft"
        assert len(created["findings"]) == 2
        assert any("already-exists" in f for f in created["findings"])
        tid = created["id"]

        # Explicit review-ticket endpoint returns passed=False + findings
        status, rev = _post_json(port, f"/api/task/{tid}/review-ticket")
        assert status == 200
        assert rev["ok"] is True
        assert rev["passed"] is False
        assert len(rev["findings"]) == 2

        # Overview carries ticket_review badge state and ticket_findings
        ov = _get_json(port, "/api/overview")
        row = next(t for t in ov["tasks"] if t["id"] == tid)
        assert row["ticket_review"] == "revise"
        assert row["ticket_findings"] == rev["findings"]

        # Mark Ready fails with 409 and returns concrete findings
        status, ready_fail = _post_json(port, f"/api/task/{tid}/ready")
        assert status == 409
        assert ready_fail["ok"] is False
        assert ready_fail["error"] == "Ticket review failed"
        assert len(ready_fail["findings"]) == 2

        # Once reviewer passes, review-ticket clears findings and ready succeeds
        monkeypatch.setenv("MOCK_REVIEW_MODE", "pass")
        status, rev_ok = _post_json(port, f"/api/task/{tid}/review-ticket")
        assert status == 200
        assert rev_ok == {"ok": True, "passed": True, "findings": []}

        ov_pass = _get_json(port, "/api/overview")
        row_pass = next(t for t in ov_pass["tasks"] if t["id"] == tid)
        assert row_pass["ticket_review"] == "pass"
        assert row_pass["ticket_findings"] == []

        status, ready_ok = _post_json(port, f"/api/task/{tid}/ready")
        assert status == 200
        assert ready_ok["ok"] is True


def test_index_html_includes_ticket_review_findings_and_collapsible_summary(tmp_path: Path) -> None:
    cfg = _setup_repo(tmp_path, require_ticket_review=True)
    with _serve(cfg) as (port, _):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
            html = resp.read().decode("utf-8")

    # Review Ticket action on draft tasks
    assert 'data-act="review-ticket"' in html
    assert "Review Ticket" in html

    # Ticket review badge + findings card + findings alert formatting
    assert "t.ticket_review" in html
    assert "Ticket: ${esc(t.ticket_review)}" in html
    assert "t.ticket_findings" in html
    assert "Ticket Review Findings" in html
    assert "j.findings" in html

    # Collapsible PR summary rendering with safe escaping (no raw injection)
    assert "dj.summary" in html
    assert "PR / Change Summary" in html
    assert "renderSummary" in html
    assert '<details class="summary-details"><summary>${esc(title)}</summary>' in html
    assert "renderSafeMarkdown" in html

    # Two-part ticket template in new-task drawer (aligned with DEFAULT_TASK_BODY)
    assert "## Summary" in html
    assert "## Source" in html
    assert "## Done when" in html
    assert "## Out of scope" in html
    assert "<details><summary>Agent Context</summary>" in html
    assert "One-sentence summary of the outcome for a human reader." in html
    assert "List targeted tests or commands that prove the change works." in html
    assert "require_ticket_review" in html

    # Zero external CDN loads
    assert 'src="http' not in html.lower()
    assert 'href="http' not in html.lower()
