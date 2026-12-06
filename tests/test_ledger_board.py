"""Unit and HTTP tests for PR 4: proposals, per-proposal dismissal, eval_depth, and Mission Control API."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import threading
import urllib.error
import urllib.request

import pytest

from harness.board import _cached_ledger_summary, build_overview, make_handler
from harness.config import HarnessConfig
from harness.ledger import append_entry, append_proposal, append_reflection, fold_ledger, promote_proposal, read_records, set_proposal_status
from harness.tasks import load_state


def test_proposals_dismissal_and_eval_depth_pure(tmp_path: Path) -> None:
    cfg = HarnessConfig(root=tmp_path, project_name="demo", ledger_enabled=True, self_improve_max_depth=1)
    lpath = cfg.resolved_ledger_path

    eid1 = append_entry(lpath, {"task_id": "T-001", "dedup_key": "T-001:a", "verdict": "regressed", "needs_reflection": True})
    append_reflection(lpath, eid1, {"problem_key": "cli/help", "title": "Help missing"})
    p1 = append_proposal(lpath, {"problem_key": "cli/help", "title": "Add help v1", "rationale": "r1", "source_entry_id": eid1, "eval_depth": 0})
    assert p1 == "P-0001"
    # Dedupes open proposal on same problem_key
    assert append_proposal(lpath, {"problem_key": "cli/help", "title": "Dup", "rationale": "r", "source_entry_id": eid1, "eval_depth": 0}) == "P-0001"

    # Per-proposal dismissal does NOT silence problem_key forever (C12)
    set_proposal_status(lpath, p1, "dismissed", reason="wrong fix")
    p2 = append_proposal(lpath, {"problem_key": "cli/help", "title": "Add help v2", "rationale": "r2", "source_entry_id": eid1, "eval_depth": 0})
    assert p2 == "P-0002"

    # Promoting writes tasks/T-001.md (draft) and stores eval_depth=1 in TaskState (not frontmatter) (C12)
    task = promote_proposal(cfg, p2, ready=False)
    assert task.id == "T-001"
    assert "eval_depth" not in task.path.read_text(encoding="utf-8")
    st = load_state(cfg.state_path, task.id)
    assert st.status == "draft" and st.eval_depth == 1
    assert fold_ledger(read_records(lpath))["proposals_by_id"][p2]["status"] == "promoted"


def test_board_ledger_endpoints_and_mtime_cache(tmp_path: Path) -> None:
    cfg = HarnessConfig(root=tmp_path, project_name="demo", ledger_enabled=True)
    lpath = cfg.resolved_ledger_path
    eid = append_entry(lpath, {"task_id": "T-001", "dedup_key": "T-001:a", "verdict": "regressed", "needs_reflection": True})
    append_reflection(lpath, eid, {"problem_key": "sim/drift", "title": "Sim drift"})
    p1 = append_proposal(lpath, {"problem_key": "sim/drift", "title": "Fix drift", "rationale": "r", "source_entry_id": eid, "eval_depth": 0})
    p2 = append_proposal(lpath, {"problem_key": "sim/other", "title": "Fix other", "rationale": "r2", "source_entry_id": eid, "eval_depth": 0})

    # mtime cache returns identical object on repeated polls (C18)
    s1 = _cached_ledger_summary(cfg)
    s2 = _cached_ledger_summary(cfg)
    assert s1 is s2 and len(s1["proposals"]) == 2
    assert "ledger" in build_overview(cfg)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        def _post(path: str, data: dict, origin: str | None = None):
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(data).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": origin or f"http://127.0.0.1:{cfg.board_port}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        # Same-origin guard rejects cross-origin POST
        try:
            _post(f"/api/ledger/proposals/{p1}/promote", {}, origin="http://evil.example")
            raise AssertionError("Expected 403")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        # Promote, dismiss, invalidate all succeed
        code, body = _post(f"/api/ledger/proposals/{p1}/promote", {})
        assert code == 200 and body["ok"] and body["task_id"] == "T-001"
        code, body = _post(f"/api/ledger/proposals/{p2}/dismiss", {"reason": "no"})
        assert code == 200 and body["ok"]
        code, body = _post(f"/api/ledger/{eid}/invalidate", {"reason": "bad probe"})
        assert code == 200 and body["ok"]

        with urllib.request.urlopen(f"{base}/api/overview", timeout=5) as resp:
            ov = json.loads(resp.read().decode("utf-8"))
        assert ov["ledger"]["proposals"] == []
        assert ov["ledger"]["entries"][0]["invalidated"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_cross_origin_refusal_reads_body_before_replying(tmp_path: Path) -> None:
    """Replying with the body unread lets Windows reset the connection and lose the 403."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(HarnessConfig(root=tmp_path, project_name="demo")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(srv.server_address, timeout=0.3) as conn:
            conn.sendall(b"POST /api/pause HTTP/1.1\r\nHost: x\r\nOrigin: http://evil.example\r\nContent-Length: 2\r\n\r\n")
            with pytest.raises(socket.timeout):
                conn.recv(1)
            conn.settimeout(5)
            conn.sendall(b"{}")
            assert b" 403 " in conn.recv(1024)
    finally:
        srv.shutdown()
        srv.server_close()
