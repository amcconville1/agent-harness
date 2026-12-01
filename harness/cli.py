"""CLI entry point for agent-harness."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .board import serve_board
from .config import ConfigError, DEFAULT_CONFIG_NAME, STARTER_TOML, load_config
from .git_ops import GitError, current_branch, rebase_and_fast_forward, remove_worktree, revert_commit
from .loop import land_task, review_and_revise_ticket, review_ticket, run_task, tick_once
from .pr_ops import merge_pr, pr_auth_status, pr_available
from .runners import runner_available
from .tasks import (
    create_task,
    is_paused,
    list_tasks,
    load_state,
    log_event,
    save_state,
    set_paused,
    ticket_review_current,
)


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve()
    cfg_path = root / DEFAULT_CONFIG_NAME
    if cfg_path.exists() and not args.force:
        print(f"{cfg_path} already exists (use --force to overwrite).")
        return 1
    try:
        branch = current_branch(root)
    except GitError:
        branch = "main"
    name = args.name or root.name
    cfg_path.write_text(STARTER_TOML.format(name=name, branch=branch), encoding="utf-8", newline="\n")
    print(f"Created {cfg_path} (project={name}, focus_branch={branch}).")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    print(f"Project: {cfg.project_name} ({cfg.root})")
    print(f"Focus branch: {cfg.focus_branch} | Paused: {is_paused(cfg.state_path)}")
    print("Runners:")
    for r in cfg.runners.values():
        status = "OK" if runner_available(r) else "missing"
        print(f"  - {r.name:10s} ({r.kind:6s}) {r.command}: {status}")
    print("Tiers:")
    for name, target in cfg.tiers.items():
        print(f"  - {name:10s} -> {target.runner} / {target.model}")
    print(f"Checks: {len(cfg.checks)} configured (GPU checks {'on' if cfg.gpu_checks_enabled else 'off'})")
    if cfg.pr_enabled:
        if not pr_available(cfg):
            print(f"PR provider: {cfg.pr_command}: missing")
        else:
            authed, _detail = pr_auth_status(cfg)
            status = "OK (authenticated)" if authed else f"not logged in — run `{cfg.pr_command} auth login`"
            print(f"PR provider: {cfg.pr_command}: {status}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    tasks = list_tasks(cfg.tasks_path)
    paused = "PAUSED" if is_paused(cfg.state_path) else "ACTIVE"
    print(f"{cfg.project_name} [{paused}] focus={cfg.focus_branch} tasks={len(tasks)}")
    for t in tasks:
        st = load_state(cfg.state_path, t.id)
        note = f"  ({st.note})" if st.note else ""
        print(f"  {t.id}  {st.status:11s}  {t.title}{note}")
    return 0


def _find_task(cfg, tid: str):
    tasks = {t.id: t for t in list_tasks(cfg.tasks_path)}
    return tasks.get(tid)


def _print_ticket_findings(tid: str, findings: list[str], *, hint_force: bool = False) -> None:
    print(f"{tid}: ticket review REVISE")
    for f in findings:
        print(f"  - {f}")
    if hint_force:
        print(f"Revise {tid} and retry, or pass --force to override.")


def cmd_task(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    if args.task_cmd == "new":
        t = create_task(
            cfg.tasks_path,
            args.title,
            brief=args.brief or "",
            body=args.body or "",
            depends_on=args.depends_on or [],
            checks=args.check or [],
            human_gate=args.human_gate or "",
        )
        st = load_state(cfg.state_path, t.id)
        needs_review = args.review or (args.ready and cfg.require_ticket_review and not args.force)
        if needs_review:
            passed, findings, _ = review_and_revise_ticket(cfg, t)
            st = load_state(cfg.state_path, t.id)
            if not passed:
                st.status = "draft"
                save_state(cfg.state_path, st)
                print(f"Created {t.id} (draft): {t.path}")
                _print_ticket_findings(t.id, findings, hint_force=bool(args.ready))
                return 1
            st.status = "ready" if args.ready else "draft"
            st.note = "" if args.ready else st.note
            save_state(cfg.state_path, st)
            print(f"Created {t.id} ({st.status}): {t.path}")
            print(f"{t.id}: ticket review PASS")
            return 0
        st.status = "ready" if args.ready else "draft"
        save_state(cfg.state_path, st)
        print(f"Created {t.id} ({st.status}): {t.path}")
        return 0
    if args.task_cmd == "list":
        return cmd_status(args)
    if args.task_cmd == "review":
        task = _find_task(cfg, args.id)
        if task is None:
            print(f"Task {args.id} not found in {cfg.tasks_path}")
            return 1
        if args.revise:
            passed, findings, _ = review_and_revise_ticket(cfg, task, auto_revise=True)
        else:
            passed, findings, _ = review_ticket(cfg, task)
        if passed:
            if args.ready:
                st = load_state(cfg.state_path, task.id)
                st.status = "ready"
                st.note = ""
                save_state(cfg.state_path, st)
                print(f"{task.id}: ticket review PASS (marked ready)")
            else:
                print(f"{task.id}: ticket review PASS")
            return 0
        _print_ticket_findings(task.id, findings)
        return 1
    if args.task_cmd in ("ready", "park"):
        task = _find_task(cfg, args.id)
        if task is None:
            print(f"Task {args.id} not found in {cfg.tasks_path}")
            return 1
        st = load_state(cfg.state_path, args.id)
        if args.task_cmd == "ready":
            if cfg.require_ticket_review and not args.force and not ticket_review_current(task, st):
                passed, findings, _ = review_and_revise_ticket(cfg, task)
                st = load_state(cfg.state_path, args.id)
                if not passed:
                    _print_ticket_findings(task.id, findings, hint_force=True)
                    return 1
            st.status = "ready"
            st.note = ""
        else:
            st.status = "parked"
        save_state(cfg.state_path, st)
        print(f"{args.id}: {st.status}")
        return 0
    if args.task_cmd == "approve":
        st = load_state(cfg.state_path, args.id)
        wt = cfg.resolved_worktree_dir / args.id
        if cfg.pr_enabled and st.pr_url:
            merged_pr = merge_pr(cfg, st.pr_url)
            if not merged_pr.ok:
                print(f"{args.id}: PR merge failed: {merged_pr.error}")
                return 1
            st.status = "done"
            st.gate_reason = ""
            st.protected_paths = []
            st.visual_gate_paths = []
            label = f"PR #{st.pr_number}" if st.pr_number else st.pr_url
            st.note = f"Approved & merged {label}"
            save_state(cfg.state_path, st)
            log_event(
                cfg.state_path,
                "pr.merged",
                task=args.id,
                url=st.pr_url,
                number=st.pr_number,
                method=cfg.pr_merge_method,
            )
            log_event(cfg.state_path, "task.done", task=args.id, pr_url=st.pr_url, pr_number=st.pr_number)
            if wt.exists():
                remove_worktree(cfg.root, wt)
            print(f"{args.id}: merged {label} ({st.pr_url})")
            return 0
        if not st.branch or not wt.exists():
            print(f"{args.id}: no active worktree to approve/merge.")
            return 1
        merged = rebase_and_fast_forward(cfg.root, wt, st.branch, cfg.focus_branch)
        if not merged.ok:
            print(f"{args.id}: merge failed: {merged.error}")
            return 1
        st.status = "done"
        st.landed_commit = merged.commit
        st.gate_reason = ""
        st.protected_paths = []
        st.visual_gate_paths = []
        st.note = f"Approved & merged {merged.commit[:8]}"
        save_state(cfg.state_path, st)
        remove_worktree(cfg.root, wt)
        print(f"{args.id}: merged {merged.commit[:8]} onto {cfg.focus_branch}")
        return 0
    if args.task_cmd == "land":
        task = _find_task(cfg, args.id)
        if task is None:
            print(f"Task {args.id} not found in {cfg.tasks_path}")
            return 1
        st = land_task(cfg, task, approved_protected=args.approve_protected)
        print(f"{st.id}: {st.status} — {st.note}")
        return 0 if st.status == "done" else 1
    if args.task_cmd == "request-changes":
        task = _find_task(cfg, args.id)
        if task is None:
            print(f"Task {args.id} not found in {cfg.tasks_path}")
            return 1
        feedback = (args.feedback or "").strip()
        if not feedback:
            print("error: --feedback is required")
            return 1
        st = load_state(cfg.state_path, args.id)
        st.human_feedback.append(feedback)
        st.status = "ready"
        st.gate_reason = ""
        st.protected_paths = []
        st.visual_gate_paths = []
        st.note = f"Changes requested: {feedback[:180]}"
        save_state(cfg.state_path, st)
        log_event(
            cfg.state_path,
            "task.changes_requested",
            task=args.id,
            feedback=feedback[:300],
            rerun=bool(args.rerun),
        )
        if args.rerun:
            st = run_task(cfg, task)
            print(f"{st.id}: {st.status} — {st.note}")
            return 0 if st.status == "done" else 1
        print(f"{args.id}: ready (changes requested)")
        return 0
    return 1


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    tasks = {t.id: t for t in list_tasks(cfg.tasks_path)}
    if args.id not in tasks:
        print(f"Task {args.id} not found in {cfg.tasks_path}")
        return 1
    st = run_task(cfg, tasks[args.id], approved_protected=args.approve_protected, force=args.force)
    print(f"{st.id}: {st.status} — {st.note}")
    return 0 if st.status == "done" else 1


def cmd_tick(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    ran = tick_once(cfg)
    print(f"tick: ran {len(ran)} task(s)")
    for st in ran:
        print(f"  {st.id}: {st.status} — {st.note}")
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    paused = args.cmd == "pause"
    set_paused(cfg.state_path, paused)
    print(f"{cfg.project_name}: {'paused' if paused else 'resumed'}")
    return 0


def cmd_revert(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    st = load_state(cfg.state_path, args.id)
    if not st.landed_commit:
        print(f"{args.id}: has no landed commit recorded.")
        return 1
    new_sha = revert_commit(cfg.root, cfg.focus_branch, st.landed_commit)
    st.status = "parked"
    st.note = f"Reverted {st.landed_commit[:8]} in {new_sha[:8]}"
    save_state(cfg.state_path, st)
    print(f"{args.id}: reverted in {new_sha[:8]}")
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    serve_board(cfg)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="harness", description="Thin vendor-agnostic agent harness.")
    p.add_argument("--project", help="Path to target project root containing harness.toml")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="Create a starter harness.toml")
    pi.add_argument("path", nargs="?", default=".")
    pi.add_argument("--name")
    pi.add_argument("--force", action="store_true")
    pi.set_defaults(func=cmd_init)

    pd = sub.add_parser("doctor", help="Check project config and available agent runners")
    pd.set_defaults(func=cmd_doctor)

    ps = sub.add_parser("status", help="Show task queue and status")
    ps.set_defaults(func=cmd_status)

    pt = sub.add_parser("task", help="Manage tasks")
    tsub = pt.add_subparsers(dest="task_cmd", required=True)
    ptn = tsub.add_parser("new")
    ptn.add_argument("title")
    ptn.add_argument("--brief")
    ptn.add_argument("--body")
    ptn.add_argument("--depends-on", action="append", default=[])
    ptn.add_argument("--check", action="append", default=[])
    ptn.add_argument("--human-gate", default="")
    ptn.add_argument("--ready", action="store_true")
    ptn.add_argument("--review", action="store_true")
    ptn.add_argument("--force", action="store_true")
    ptn.set_defaults(func=cmd_task)
    tsub.add_parser("list").set_defaults(func=cmd_task)
    for name in ("ready", "park", "approve", "review", "land", "request-changes"):
        sp = tsub.add_parser(name)
        sp.add_argument("id")
        if name == "ready":
            sp.add_argument("--force", action="store_true")
        if name == "review":
            sp.add_argument("--revise", action="store_true")
            sp.add_argument("--ready", action="store_true")
        if name == "land":
            sp.add_argument("--approve-protected", action="store_true")
        if name == "request-changes":
            sp.add_argument("--feedback", required=True)
            sp.add_argument("--rerun", action="store_true")
        sp.set_defaults(func=cmd_task)

    pr = sub.add_parser("run", help="Run one task end-to-end")
    pr.add_argument("id")
    pr.add_argument("--approve-protected", action="store_true")
    pr.add_argument("--force", action="store_true")
    pr.set_defaults(func=cmd_run)

    sub.add_parser("tick", help="Advance ready tasks once").set_defaults(func=cmd_tick)
    sub.add_parser("pause", help="Pause automated task pickups").set_defaults(func=cmd_pause)
    sub.add_parser("resume", help="Resume automated task pickups").set_defaults(func=cmd_pause)

    prv = sub.add_parser("revert", help="Revert a merged task commit")
    prv.add_argument("id")
    prv.set_defaults(func=cmd_revert)

    sub.add_parser("board", help="Start Mission Control web UI").set_defaults(func=cmd_board)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, GitError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
