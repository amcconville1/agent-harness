"""Clean 3-page Mission Control HTTP server (localhost only, same-origin POST guard)."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from urllib.parse import urlparse

from .config import HarnessConfig
from .git_ops import (
    GitError,
    changed_files,
    diff_text,
    git,
    revert_commit,
)
from .ledger import append_invalidation, fold_ledger, promote_proposal, read_records, set_proposal_status
from .loop import approve_task, request_changes, review_and_revise_ticket, run_task
from .runners import runner_available
from .tasks import (
    TASK_ID_RE,
    create_task,
    is_paused,
    list_tasks,
    load_state,
    log_event,
    save_state,
    set_paused,
    ticket_review_current,
)


STATIC_INDEX = Path(__file__).parent / "static" / "index.html"
MEDIA_TYPES = {
    ".webp": ("image/webp", "image"),
    ".png": ("image/png", "image"),
    ".jpg": ("image/jpeg", "image"),
    ".jpeg": ("image/jpeg", "image"),
    ".gif": ("image/gif", "image"),
    ".svg": ("image/svg+xml", "image"),
    ".mp4": ("video/mp4", "video"),
    ".webm": ("video/webm", "video"),
}


def task_artifacts(cfg: HarnessConfig, tid: str) -> list[dict]:
    """List safe visual artifacts dropped in `.harness/artifacts/<tid>/`."""
    folder = cfg.artifacts_path / tid
    if not folder.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(folder.iterdir()):
        if not p.is_file():
            continue
        meta = MEDIA_TYPES.get(p.suffix.lower())
        if not meta:
            continue
        out.append({"name": p.name, "kind": meta[1], "url": f"/api/task/{tid}/artifacts/{p.name}"})
    return out


def _read_recent_events(ev_path: Path, limit: int = 40, max_bytes: int = 65_536) -> list[dict]:
    """Read the last `limit` JSONL events without loading huge histories into memory."""
    if not ev_path.is_file():
        return []
    with ev_path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        start = max(0, size - max_bytes)
        fh.seek(start)
        raw = fh.read().decode("utf-8", errors="replace")
    lines = raw.splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # drop partial first line when seeking mid-file
    events: list[dict] = []
    for ln in reversed(lines[-limit:]):
        try:
            events.append(json.loads(ln))
        except json.JSONDecodeError:
            pass
    return events


_LEDGER_CACHE: dict[str, tuple[int, int, dict]] = {}


def _cached_ledger_summary(cfg: HarnessConfig) -> dict:
    """Fold ledger only when file mtime_ns or size changes (C18)."""
    lpath = cfg.resolved_ledger_path
    if not lpath.is_file():
        return {"entries": [], "proposals": [], "problems": []}
    try:
        st = lpath.stat()
    except OSError:
        return {"entries": [], "proposals": [], "problems": []}
    key = str(lpath)
    hit = _LEDGER_CACHE.get(key)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    folded = fold_ledger(read_records(lpath))
    summary = {
        "entries": list(reversed(folded["entries"][-20:])),
        "proposals": [p for p in folded["proposals"] if p.get("status") == "proposed"],
        "problems": list(folded["problems"].values()),
    }
    _LEDGER_CACHE[key] = (st.st_mtime_ns, st.st_size, summary)
    return summary


def build_overview(cfg: HarnessConfig, active_runs: set[str] | None = None) -> dict:
    tasks = list_tasks(cfg.tasks_path)
    rows = []
    counts = {"draft": 0, "ready": 0, "running": 0, "review": 0, "needs-human": 0, "done": 0, "parked": 0}
    total_cost = 0.0
    live = active_runs or set()
    for t in tasks:
        st = load_state(cfg.state_path, t.id)
        counts[st.status] = counts.get(st.status, 0) + 1
        total_cost += st.cost_usd
        rows.append(
            {
                "id": t.id,
                "title": t.title,
                "brief": t.brief or "General",
                "depends_on": t.depends_on,
                "checks": t.checks,
                "human_gate": t.human_gate,
                "body": t.body,
                "live": t.id in live,
                **st.to_dict(),
            }
        )

    events = _read_recent_events(cfg.state_path / "events.jsonl", limit=40)

    runners = [
        {"name": r.name, "kind": r.kind, "command": r.command, "available": runner_available(r)}
        for r in cfg.runners.values()
    ]
    tiers = {k: {"runner": v.runner, "model": v.model} for k, v in cfg.tiers.items()}
    return {
        "project": {
            "name": cfg.project_name,
            "root": str(cfg.root),
            "focus_branch": cfg.focus_branch,
            "paused": is_paused(cfg.state_path),
            "concurrency": cfg.concurrency,
            "review_max_rounds": cfg.review_max_rounds,
            "require_ticket_review": cfg.require_ticket_review,
            "pr_enabled": cfg.pr_enabled,
            "gpu_checks_enabled": cfg.gpu_checks_enabled,
            "protected": list(cfg.protected),
            "visual_gate_paths": list(cfg.visual_gate_paths),
            "extensions": cfg.extensions,
        },
        "counts": counts,
        "total_cost_usd": round(total_cost, 4),
        "tasks": rows,
        "runners": runners,
        "tiers": tiers,
        "checks": [{"name": c.name, "command": c.command, "gpu": c.gpu} for c in cfg.checks],
        "events": events,
        "ledger": _cached_ledger_summary(cfg),
    }


def task_diff_payload(cfg: HarnessConfig, tid: str) -> dict:
    """Return git diff, changed files, PR summary, and visual artifacts for a task."""
    st = load_state(cfg.state_path, tid)
    wt = cfg.resolved_worktree_dir / tid
    arts = task_artifacts(cfg, tid)
    summary_path = cfg.state_path / "summaries" / f"{tid}.md"
    summary = summary_path.read_text(encoding="utf-8", errors="replace") if summary_path.is_file() else ""
    try:
        if wt.exists():
            return {
                "source": f"worktree ({st.branch or tid})",
                "files": changed_files(wt, cfg.focus_branch),
                "diff": diff_text(wt, cfg.focus_branch),
                "artifacts": arts,
                "summary": summary,
            }
        if st.landed_commit:
            out = git(cfg.root, "show", "--patch", st.landed_commit)[:40_000]
            files_out = git(cfg.root, "show", "--pretty=", "--name-only", st.landed_commit)
            files = [f.strip() for f in files_out.splitlines() if f.strip()]
            return {
                "source": f"commit {st.landed_commit[:8]}",
                "files": files,
                "diff": out,
                "artifacts": arts,
                "summary": summary,
            }
    except GitError as exc:
        return {"source": "error", "files": [], "diff": str(exc), "artifacts": arts, "summary": summary}
    return {"source": "none", "files": [], "diff": "", "artifacts": arts, "summary": summary}


def make_handler(cfg: HarnessConfig):
    port = cfg.board_port
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    active_runs: set[str] = set()
    run_lock = threading.Lock()

    def _start_background_run(tid: str) -> tuple[bool, str]:
        tasks = {t.id: t for t in list_tasks(cfg.tasks_path)}
        if tid not in tasks:
            return False, f"Task {tid} not found"
        if load_state(cfg.state_path, tid).status == "done":
            return False, f"Task {tid} is already done"
        with run_lock:
            if tid in active_runs:
                return False, f"Task {tid} is already running"
            active_runs.add(tid)

        def _worker() -> None:
            try:
                run_task(cfg, tasks[tid])
            except Exception as exc:  # noqa: BLE001 - record failure cleanly on task state
                st = load_state(cfg.state_path, tid)
                st.status = "needs-human"
                st.gate_reason = "escalation"
                st.note = f"Run error: {exc}"
                save_state(cfg.state_path, st)
                log_event(cfg.state_path, "task.error", task=tid, error=str(exc))
            finally:
                with run_lock:
                    active_runs.discard(tid)

        threading.Thread(target=_worker, name=f"harness-run-{tid}", daemon=True).start()
        return True, f"Started {tid}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send_json(self, payload: dict, status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _same_origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            return bool(origin and origin in allowed_origins)

        def _read_body(self) -> dict:
            n = int(self.headers.get("Content-Length") or "0")
            if n <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                raw = STATIC_INDEX.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/overview":
                with run_lock:
                    snap = set(active_runs)
                self._send_json(build_overview(cfg, snap))
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "task" and parts[3] == "diff":
                tid = parts[2]
                if not TASK_ID_RE.match(tid):
                    self._send_json({"error": "Invalid task id"}, status=400)
                    return
                self._send_json(task_diff_payload(cfg, tid))
                return
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "task" and parts[3] == "artifacts":
                tid, name = parts[2], parts[4]
                if not TASK_ID_RE.match(tid) or Path(name).name != name or name in ("", ".", ".."):
                    self._send_json({"error": "Invalid artifact path"}, status=400)
                    return
                meta = MEDIA_TYPES.get(Path(name).suffix.lower())
                target = (cfg.artifacts_path / tid / name).resolve()
                root = (cfg.artifacts_path / tid).resolve()
                if not meta or target.parent != root or not target.is_file():
                    self._send_json({"error": "Artifact not found"}, status=404)
                    return
                raw = target.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", meta[0])
                self.send_header("Content-Security-Policy", "sandbox")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            body = self._read_body()  # before any reply: closing with unread data can reset the connection
            if not self._same_origin_ok():
                self._send_json({"error": "Cross-origin POST refused"}, status=403)
                return
            path = urlparse(self.path).path

            if path == "/api/pause":
                paused = bool(body.get("paused", True))
                set_paused(cfg.state_path, paused)
                log_event(cfg.state_path, "board.pause", paused=paused)
                self._send_json({"ok": True, "paused": paused})
                return

            if path == "/api/task/new":
                title = str(body.get("title", "")).strip()
                if not title:
                    self._send_json({"error": "title is required"}, status=400)
                    return
                t = create_task(
                    cfg.tasks_path,
                    title,
                    brief=str(body.get("brief", "")).strip(),
                    body=str(body.get("body", "")).strip(),
                    human_gate=str(body.get("human_gate", "")).strip(),
                )
                st = load_state(cfg.state_path, t.id)
                findings: list[str] = []
                if body.get("ready"):
                    if cfg.require_ticket_review and not body.get("force"):
                        passed, findings, _ = review_and_revise_ticket(cfg, t)
                        st = load_state(cfg.state_path, t.id)
                        st.status = "ready" if passed else "draft"
                    else:
                        st.status = "ready"
                else:
                    st.status = "draft"
                save_state(cfg.state_path, st)
                self._send_json({"ok": True, "id": t.id, "status": st.status, "findings": findings})
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "ledger" and parts[2] == "proposals":
                pid, action = parts[3], parts[4]
                try:
                    if action == "promote":
                        t = promote_proposal(cfg, pid, ready=bool(body.get("ready", False)))
                        self._send_json({"ok": True, "task_id": t.id})
                        return
                    if action == "dismiss":
                        set_proposal_status(cfg.resolved_ledger_path, pid, "dismissed", reason=str(body.get("reason", "")))
                        self._send_json({"ok": True})
                        return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                    return
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "ledger" and parts[3] == "invalidate":
                lid = parts[2]
                reason = str(body.get("reason", "")).strip() or "Invalidated from Mission Control"
                try:
                    append_invalidation(cfg.resolved_ledger_path, lid, reason)
                    self._send_json({"ok": True})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                return
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "task":
                tid, action = parts[2], parts[3]
                if not TASK_ID_RE.match(tid):
                    self._send_json({"error": "Invalid task id"}, status=400)
                    return
                st = load_state(cfg.state_path, tid)
                if action == "review-ticket":
                    task = next((t for t in list_tasks(cfg.tasks_path) if t.id == tid), None)
                    if task is None:
                        self._send_json({"error": f"Task {tid} not found"}, status=404)
                        return
                    passed, findings, _ = review_and_revise_ticket(cfg, task)
                    self._send_json({"ok": True, "passed": passed, "findings": findings})
                    return
                if action == "ready":
                    task = next((t for t in list_tasks(cfg.tasks_path) if t.id == tid), None)
                    if task is None:
                        self._send_json({"error": f"Task {tid} not found"}, status=404)
                        return
                    if cfg.require_ticket_review and not body.get("force") and not ticket_review_current(task, st):
                        passed, findings, _ = review_and_revise_ticket(cfg, task)
                        st = load_state(cfg.state_path, tid)
                        if not passed:
                            self._send_json({"ok": False, "error": "Ticket review failed", "findings": findings}, status=409)
                            return
                    st.status = "ready"
                    st.note = ""
                    save_state(cfg.state_path, st)
                    self._send_json({"ok": True})
                    return
                if action == "park":
                    st.status = "parked"
                    save_state(cfg.state_path, st)
                    self._send_json({"ok": True})
                    return
                if action == "run":
                    ok, msg = _start_background_run(tid)
                    self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
                    return
                if action == "request-changes":
                    task = next((t for t in list_tasks(cfg.tasks_path) if t.id == tid), None)
                    if task is None:
                        self._send_json({"error": f"Task {tid} not found"}, status=404)
                        return
                    feedback = str(body.get("feedback", "")).strip()
                    if not feedback:
                        self._send_json({"error": "feedback is required"}, status=400)
                        return
                    rerun = bool(body.get("rerun", False))
                    request_changes(cfg, tid, feedback, rerun=rerun)
                    if rerun:
                        ok, msg = _start_background_run(tid)
                        self._send_json({"ok": ok, "rerun": ok, "message": msg}, status=200 if ok else 409)
                        return
                    self._send_json({"ok": True, "rerun": False})
                    return
                if action == "approve":
                    try:
                        ok, st_after, err = approve_task(cfg, tid, force=bool(body.get("force")))
                    except GitError as exc:
                        self._send_json({"error": str(exc)}, status=409)
                        return
                    if not ok:
                        status_code = 400 if "No active worktree" in err else 409
                        self._send_json({"error": err}, status=status_code)
                        return
                    if cfg.pr_enabled and st_after.pr_url:
                        self._send_json({"ok": True, "pr_url": st_after.pr_url})
                    else:
                        self._send_json({"ok": True, "commit": st_after.landed_commit})
                    return
                if action == "revert":
                    if not st.landed_commit:
                        self._send_json({"error": "Task has no merged commit to revert"}, status=400)
                        return
                    try:
                        sha = revert_commit(cfg.root, cfg.focus_branch, st.landed_commit)
                    except GitError as exc:
                        self._send_json({"error": str(exc)}, status=409)
                        return
                    st.status = "parked"
                    st.note = f"Reverted {st.landed_commit[:8]} in {sha[:8]}"
                    save_state(cfg.state_path, st)
                    log_event(cfg.state_path, "task.reverted", task=tid, commit=sha)
                    self._send_json({"ok": True, "commit": sha})
                    return

            self._send_json({"error": "Unknown route"}, status=404)

    return Handler


def serve_board(cfg: HarnessConfig) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", cfg.board_port), make_handler(cfg))
    print(f"Mission Control ({cfg.project_name}): http://127.0.0.1:{cfg.board_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
