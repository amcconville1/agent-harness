"""CLI entry point for agent-harness."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from .board import serve_board
from .cards import render_decision_card, render_inbox
from .config import ConfigError, DEFAULT_CONFIG_NAME, HarnessConfig, STARTER_TOML, load_config
from .eval_gate import check_eval_protection, eval_task_commit, find_inline_eval, is_ancestor, load_baseline, run_eval
from .git_ops import GitError, current_branch, git, match_protected, revert_commit
from .learned import adopt_rule_proposal
from .ledger import (
    SHARED_LEDGER_ENV,
    append_invalidation,
    fold_ledger,
    promote_proposal,
    read_records,
    render_shared_summary,
    render_summary,
    set_proposal_status,
)
from .loop import (
    approve_task,
    land_task,
    request_changes,
    review_and_revise_ticket,
    review_ticket,
    run_task,
    tick_once,
)
from .pr_ops import pr_auth_status, pr_available
from .reflect import reflect_pending
from .routing import load_cooldowns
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


def _inline_eval_warnings(cfg: HarnessConfig, *, focus_exists: bool) -> list[str]:
    """Warn when the inline eval is missing, has no baseline, or has one that left the focus branch."""
    if not cfg.eval_enabled:
        return []
    inline = find_inline_eval(cfg)
    if inline is None:
        return ["`[eval].enabled = true` but no `[[evals]]` entry sets `inline = true`."]
    save_cmd = f"`harness eval --suite {inline.name} --baseline`"
    base = load_baseline(cfg.state_path, inline.name)
    if base is None:
        return [f"Inline eval `{inline.name}` has no baseline yet (commit setup, then run {save_cmd})."]
    commit = str(base.get("commit", ""))
    if focus_exists and commit and not is_ancestor(cfg.root, commit, cfg.focus_branch):
        return [f"Inline eval `{inline.name}` baseline `{commit[:8]}` is not an ancestor of `{cfg.focus_branch}` (run {save_cmd})."]
    return []


def _onboarding_warnings(cfg: HarnessConfig) -> list[str]:
    """Return actionable setup warnings shared by `harness init` and `harness doctor`."""
    warnings: list[str] = []
    focus_exists = False
    try:
        in_git = git(cfg.root, "rev-parse", "--is-inside-work-tree").lower() == "true"
    except (GitError, OSError):
        in_git = False
    if not in_git:
        warnings.append("Not a git repository (run `git init` and make an initial commit).")
    else:
        try:
            git(cfg.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{cfg.focus_branch}")
            focus_exists = True
        except GitError:
            warnings.append(f"Focus branch `{cfg.focus_branch}` does not exist yet (commit first or update [project].focus_branch).")
        root_res, state_res = cfg.root.resolve(), cfg.state_path.resolve()
        if state_res.is_relative_to(root_res):
            rel_state = state_res.relative_to(root_res).as_posix()
            if rel_state and rel_state != ".":
                try:
                    git(cfg.root, "check-ignore", "-q", f"{rel_state}/")
                except GitError:
                    warnings.append(f"State dir `{rel_state}/` is not gitignored (add `{rel_state}/` to .gitignore).")
    for doc in cfg.docs:
        if not (cfg.root / doc).is_file():
            warnings.append(f"Configured doc `{doc}` not found (create it or update [project].docs).")
    if cfg.ledger_learned_doc and not match_protected([cfg.ledger_learned_doc], cfg.protected):
        warnings.append(f"Configured `[ledger].learned_doc` `{cfg.ledger_learned_doc}` is not covered by `[protected].paths`.")
    if "build" not in cfg.tiers:
        warnings.append("Missing `[tiers.build]` in harness.toml.")
    for tier_name, target in cfg.tiers.items():
        for rname in dict.fromkeys(c.runner for c in target.candidates):
            if not runner_available(cfg.runners[rname]):
                warnings.append(f"Tier `[tiers.{tier_name}]` uses runner `{rname}`, which is missing on PATH.")
    build_t, review_t = cfg.tiers.get("build"), cfg.tiers.get("review")
    if cfg.review_require_different and build_t and review_t:
        rev_pairs = {(r.runner, r.model) for r in review_t.candidates}
        if uncovered := [f"`{b.runner}/{b.model}`" for b in build_t.candidates if rev_pairs == {(b.runner, b.model)}]:
            warnings.append(
                f"[tiers.build] candidate(s) {', '.join(uncovered)} have no distinct reviewer in [tiers.review] "
                "while `[review].require_different = true`."
            )
    return warnings + _inline_eval_warnings(cfg, focus_exists=focus_exists)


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
    if branch == "HEAD":
        branch = "main"
    name = args.name or root.name
    cfg_path.write_text(STARTER_TOML.format(name=name, branch=branch), encoding="utf-8", newline="\n")
    print(f"Created {cfg_path} (project={name}, focus_branch={branch}).")
    cfg = load_config(root)
    detected = [r.name for r in cfg.runners.values() if runner_available(r)]
    print(f"Detected runners: {', '.join(detected) if detected else 'none'}")
    warnings = _onboarding_warnings(cfg)
    if warnings:
        print("Next steps before your first `harness run`:")
        for w in warnings:
            print(f"  - {w}")
        print("Run `harness doctor` after updating harness.toml and committing setup.")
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
        fbs = ", ".join(f"{f.runner}/{f.model}" for f in target.fallbacks)
        extra = f" [{target.strategy}{f'; fallbacks: {fbs}' if fbs else ''}]" if (fbs or target.strategy != "fallback") else ""
        print(f"  - {name:10s} -> {target.runner} / {target.model}{extra}")
    if cooldowns := load_cooldowns(cfg.state_path):
        print("Cooldowns:")
        for key, until in sorted(cooldowns.items()):
            print(f"  - {key} until {until.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    print(f"Checks: {len(cfg.checks)} configured (GPU checks {'on' if cfg.gpu_checks_enabled else 'off'})")
    if cfg.evals:
        print(f"Evals: {len(cfg.evals)} configured")
        for spec in cfg.evals:
            status, unprotected = check_eval_protection(cfg, spec)
            if status == "protected":
                print(f"  - {spec.name:12s} protected")
            elif status == "unprotected":
                print(f"  - {spec.name:12s} WARNING: unprotected eval script(s): {', '.join(unprotected)}")
            else:
                print(f"  - {spec.name:12s} cannot verify (no repo file token matched in command)")
    if cfg.pr_enabled:
        if not pr_available(cfg):
            print(f"PR provider: {cfg.pr_command}: missing")
        else:
            authed, _detail = pr_auth_status(cfg)
            status = "OK (authenticated)" if authed else f"not logged in — run `{cfg.pr_command} auth login`"
            print(f"PR provider: {cfg.pr_command}: {status}")
    warnings = _onboarding_warnings(cfg)
    if warnings:
        print("Setup warnings:")
        for w in warnings:
            print(f"  - WARNING: {w}")
    return 0


def _worktree_diff_stat(cfg: HarnessConfig, tid: str) -> str:
    wt = cfg.resolved_worktree_dir / tid
    try:
        return git(wt, "diff", "--shortstat", f"{cfg.focus_branch}...HEAD") if wt.is_dir() else ""
    except (GitError, OSError):
        return ""


def cmd_inbox(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    tasks = list_tasks(cfg.tasks_path)
    states = {t.id: load_state(cfg.state_path, t.id) for t in tasks}
    diffs = {t.id: _worktree_diff_stat(cfg, t.id) for t in tasks if states[t.id].status == "needs-human"}
    print(render_inbox(tasks, states, state_dir=cfg.state_path, diff_stats=diffs, focus_branch=cfg.focus_branch,
                       pr_enabled=cfg.pr_enabled, pr_merge_method=cfg.pr_merge_method), end="")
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
            eval_suite=args.eval or "",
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
    if args.task_cmd == "show":
        tasks = list_tasks(cfg.tasks_path)
        by_id = {t.id: t for t in tasks}
        if args.id not in by_id:
            print(f"Task {args.id} not found in {cfg.tasks_path}")
            return 1
        states = {t.id: load_state(cfg.state_path, t.id) for t in tasks}
        print(render_decision_card(by_id[args.id], states[args.id], state_dir=cfg.state_path, tasks_by_id=by_id,
                                   states_by_id=states, focus_branch=cfg.focus_branch, pr_enabled=cfg.pr_enabled,
                                   pr_merge_method=cfg.pr_merge_method, diff_stat=_worktree_diff_stat(cfg, args.id), full=True))
        return 0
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
            if cfg.ledger_enabled:
                probs = list(fold_ledger(read_records(cfg.resolved_ledger_path))["problems"].values())
                if probs:
                    top = sorted(probs, key=lambda x: (-x["hits"], x["problem_key"]))[:3]
                    print("Ledger hints (advisory):")
                    for p in top:
                        print(f"  - {p['problem_key']} (hits={p['hits']}): {p['title']}")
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
        ok, st, err = approve_task(cfg, args.id, force=bool(args.force))
        if not ok:
            print(f"{args.id}: {err}")
            return 1
        if cfg.pr_enabled and st.pr_url:
            label = f"PR #{st.pr_number}" if st.pr_number else st.pr_url
            print(f"{args.id}: merged {label} ({st.pr_url})")
        else:
            print(f"{args.id}: merged {st.landed_commit[:8]} onto {cfg.focus_branch}")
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
        request_changes(cfg, args.id, feedback, rerun=bool(args.rerun))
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
    log_event(cfg.state_path, "board.pause", paused=paused, source="cli")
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
    log_event(cfg.state_path, "task.reverted", task=args.id, commit=new_sha, source="cli")
    print(f"{args.id}: reverted in {new_sha[:8]}")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    if args.task and args.baseline:
        raise ValueError("--task and --baseline cannot be combined.")
    if args.task:
        res = eval_task_commit(cfg, args.task, args.suite, label=args.label or "")
    else:
        res = run_eval(
            cfg,
            args.suite,
            save_as_baseline=bool(args.baseline),
            label=args.label or "",
        )
    print(f"eval {res.suite}: {res.verdict} ({res.duration_s}s) — {res.summary}")
    if res.metrics:
        pairs = ", ".join(f"{k}={v:g}" for k, v in sorted(res.metrics.items()))
        print(f"  metrics: {pairs} (n={res.sample_size})")
    for note in res.notes:
        print(f"  note: {note}")
    return res.exit_code


def cmd_ledger(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.project) if args.project else None)
    lpath = cfg.resolved_ledger_path
    if args.ledger_cmd == "list":
        folded = fold_ledger(read_records(lpath))
        entries = folded["entries"]
        if args.verdict:
            entries = [e for e in entries if e.get("verdict") == args.verdict]
        for e in entries:
            flag = " [INVALID]" if e["invalidated"] else (" [needs-reflect]" if e.get("needs_reflection") and not e.get("reflection") else "")
            pkey = f" ({e['reflection']['problem_key']})" if e.get("reflection") else ""
            print(f"  {e['id']}  {e.get('task_id', ''):6s}  {e.get('verdict', ''):12s}{pkey}{flag}")
        if not entries:
            print("(no ledger entries)")
        return 0
    if args.ledger_cmd == "summary":
        text = render_summary(fold_ledger(read_records(lpath)))
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8", newline="\n")
            print(f"Wrote {args.out}")
        else:
            print(text, end="")
        return 0
    if args.ledger_cmd == "invalidate":
        append_invalidation(lpath, args.id, args.reason)
        print(f"{args.id}: invalidated ({args.reason})")
        return 0
    if args.ledger_cmd == "reflect":
        ok_n, err_n = reflect_pending(cfg)
        print(f"reflect: {ok_n} reflected, {err_n} failed")
        return 0 if err_n == 0 else 1
    if args.ledger_cmd == "proposals":
        folded = fold_ledger(read_records(lpath))
        items = [p for p in folded["proposals"] if args.all or p.get("status") == "proposed"]
        for p in items:
            pkind = p.get("proposal_kind", "ticket")
            print(f"  {p['id']}  [{pkind}]  {p.get('status', ''):9s}  hits={p.get('hits', 1)}  {p.get('problem_key', '')}  — {p.get('title', '')}")
        if not items:
            print("(no proposals)")
        return 0
    if args.ledger_cmd == "adopt":
        res = adopt_rule_proposal(cfg, args.id, dry_run=bool(args.dry_run))
        out = (res["diff"] or "(no changes)\n") if args.dry_run else f"{args.id}: adopted {len(res['applied'])} rule edit(s) into {res['target_doc']}\n"
        print(out, end="" if out.endswith("\n") else "\n")
        return 0
    if args.ledger_cmd == "promote":
        t = promote_proposal(cfg, args.id, ready=bool(args.ready))
        print(f"{args.id}: promoted to {t.id} ({'ready' if args.ready else 'draft'}): {t.path}")
        return 0
    if args.ledger_cmd == "dismiss":
        set_proposal_status(lpath, args.id, "dismissed", reason=args.reason or "")
        print(f"{args.id}: dismissed")
        return 0
    if args.ledger_cmd == "shared-summary":
        raw = args.path or os.environ.get(SHARED_LEDGER_ENV, "").strip()
        if not raw:
            print(f"error: pass --path or set {SHARED_LEDGER_ENV}", file=sys.stderr)
            return 1
        print(render_shared_summary(Path(raw)), end="")
        return 0
    return 1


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
    sub.add_parser("inbox", help="Show tasks waiting on human decisions").set_defaults(func=cmd_inbox)

    pt = sub.add_parser("task", help="Manage tasks")
    tsub = pt.add_subparsers(dest="task_cmd", required=True)
    ptn = tsub.add_parser("new")
    ptn.add_argument("title")
    ptn.add_argument("--brief")
    ptn.add_argument("--body")
    ptn.add_argument("--depends-on", action="append", default=[])
    ptn.add_argument("--check", action="append", default=[])
    ptn.add_argument("--human-gate", default="")
    ptn.add_argument("--eval", default="", help="Optional [[evals]] suite name or 'none'")
    ptn.add_argument("--ready", action="store_true")
    ptn.add_argument("--review", action="store_true")
    ptn.add_argument("--force", action="store_true")
    ptn.set_defaults(func=cmd_task)
    tsub.add_parser("list").set_defaults(func=cmd_task)
    for name in ("show", "ready", "park", "approve", "review", "land", "request-changes"):
        sp = tsub.add_parser(name)
        sp.add_argument("id")
        if name in ("ready", "approve"):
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

    pev = sub.add_parser("eval", help="Run a configured [[evals]] suite")
    pev.add_argument("--suite", required=True, help="Name of an [[evals]] entry in harness.toml")
    pev.add_argument("--task", default="", help="Evaluate a merged task (landed_commit vs parent)")
    pev.add_argument("--baseline", action="store_true", help="Save this run's metrics as the suite baseline")
    pev.add_argument("--label", default="", help="Optional label logged in eval.end (e.g. model-swap)")
    pev.set_defaults(func=cmd_eval)

    pl = sub.add_parser("ledger", help="Inspect and manage the improvement ledger")
    lsub = pl.add_subparsers(dest="ledger_cmd", required=True)
    pll = lsub.add_parser("list")
    pll.add_argument("--verdict", default="")
    pll.set_defaults(func=cmd_ledger)
    pls = lsub.add_parser("summary")
    pls.add_argument("--out", default="")
    pls.set_defaults(func=cmd_ledger)
    pli = lsub.add_parser("invalidate")
    pli.add_argument("id")
    pli.add_argument("--reason", required=True)
    pli.set_defaults(func=cmd_ledger)
    lsub.add_parser("reflect").set_defaults(func=cmd_ledger)
    plp = lsub.add_parser("proposals")
    plp.add_argument("--all", action="store_true")
    plp.set_defaults(func=cmd_ledger)
    plpr = lsub.add_parser("promote")
    plpr.add_argument("id")
    plpr.add_argument("--ready", action="store_true")
    plpr.set_defaults(func=cmd_ledger)
    pla = lsub.add_parser("adopt")
    pla.add_argument("id")
    pla.add_argument("--dry-run", action="store_true")
    pla.set_defaults(func=cmd_ledger)
    pld = lsub.add_parser("dismiss")
    pld.add_argument("id")
    pld.add_argument("--reason", default="")
    pld.set_defaults(func=cmd_ledger)
    plsh = lsub.add_parser("shared-summary")
    plsh.add_argument("--path", default="")
    plsh.set_defaults(func=cmd_ledger)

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
