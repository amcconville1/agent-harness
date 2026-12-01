# agent-harness

A thin, vendor-agnostic, project-agnostic orchestration harness and Mission Control for working with AI coding agents.

Zero runtime dependencies (Python 3.11+ stdlib only). Works with **any** git repository and **any** CLI agent (**Gemini**, **Claude**, **Codex**, **Cursor**, or any custom shell command).

## Philosophy

- **Best code is the code you didn't write.** Small stdlib-only core (~2.1k lines of Python + single-file HTML/CSS/JS UI). Git worktrees, deterministic project checks, and protected paths are the safety boundary — no security theater.
- **One adapter file per project (`harness.toml`).** Zero project names, languages, or frameworks inside the harness.
- **True multi-model, multi-vendor.** Roles map to capability tiers (`build`, `review`, `fast`) resolved to whatever runners/models you configure. Cross-review enforces a different `(runner, model)` than the builder.
- **Observability, not bureaucracy.** Spend, check durations, and categorized review findings log to `.harness/events.jsonl`. Reviews cap at `review.max_rounds` (default 3) and pause for a human on protected paths, unresolved blockers, or explicit `needs-human` states.

## Quick start

```bash
pip install -e ".[dev]"
pytest -q                                     # fast end-to-end suite with mock shell runner

# Inside any target git repository:
harness init                                  # creates a starter harness.toml
harness doctor                                # verifies git, runners on PATH, checks
harness task new "Add retry backoff" --brief B-001
harness task review T-001                     # optional pre-build spec + codebase review
harness task ready T-001
harness run T-001                             # worktree -> build -> checks -> review -> merge
harness tick                                  # advance ready tasks (one pass)
harness pause                                 # stop all automated pickups
harness board                                 # Mission Control at http://127.0.0.1:8765/
```

## How the loop works

1. **Pre-build ticket review (optional):** When `review.require_ticket_review = true`, `harness task ready` and `harness run` validate the structured task template (`Source`, `Done when`, `Out of scope`, `Files to read`) and run a read-only reviewer against the repo before spending builder tokens. Editing a task invalidates its digest automatically.
2. **Isolated worktree:** Creates `task/<id>` in `project.worktree_dir` off `project.focus_branch` so your main checkout stays clean.
3. **Build + deterministic checks:** Runs `[tiers.build]`, verifies commits exist and the worktree is clean, then runs enabled `[[checks]]` (passing `[loop.env]` and `HARNESS_ARTIFACTS_DIR`). Fast static checks with `continue_on_fail = true` batch their failures together; heavy checks stop early.
4. **Cross-model review:** Runs `[tiers.review]` read-only against the diff and task spec. On `VERDICT: FIX`, blockers route straight back to the builder, and follow-up rounds focus only on prior blockers. Never auto-merges unreviewed fixes after hitting `review.max_rounds`.
5. **Protected-path gate:** Any diff matching `[protected].paths` pauses cleanly in `needs-human` until you approve via Mission Control or `harness task approve <id>`.
6. **Serialized rebase, re-verify, fast-forward:** Acquires `merge.lock`, rebases onto `focus_branch`, re-runs checks if the base moved, fast-forwards `focus_branch`, cleans up the worktree, and supports one-command `harness revert <id>`.

## Mission Control (`harness board`)

Localhost-only (`127.0.0.1`) 3-tab dashboard with same-origin POST protection:
- **Mission Control:** Live pipeline columns, Needs You queue, brief progress bars, Run / Approve / Park / Revert controls, and pause toggle.
- **Tasks:** Grouped by brief with live search, resizable split-pane review drawer, syntax-colored git diff, and a visual Evidence Strip + full-screen keyboard lightbox for `.png`/`.webp`/`.mp4` artifacts dropped in `$HARNESS_ARTIFACTS_DIR`.
- **System:** Runner availability, capability tiers, protected globs, configured checks, and recent `events.jsonl` entries.

## Project configuration (`harness.toml`)

Run `harness init` to generate a starter file. Key sections:
- `[project]` — `name`, `focus_branch`, `worktree_dir`, `tasks_dir`, `state_dir`, `docs`
- `[protected]` — `paths` globs requiring human approval before merge
- `[loop]` / `[loop.env]` — `concurrency`, `build_max_attempts`, `gpu_checks_enabled`, and environment variables passed to builders/checks
- `[review]` — `max_rounds`, `require_different`, `require_ticket_review`, `ticket_rules`
- `[runners.<name>]` & `[tiers.<role>]` — `gemini`, `claude`, `codex`, `cursor`, or custom `shell` templates
- `[[checks]]` — `name`, `command`, `cwd`, `timeout_s`, `gpu`, `continue_on_fail`

## Layout

- `harness/config.py` — loads and validates `harness.toml` + starter template
- `harness/runners.py` — vendor-agnostic CLI adapters (`gemini`, `claude`, `codex`, `cursor`, `shell`) + cost/output unwrapping
- `harness/tasks.py` — Markdown task files with TOML frontmatter, template validation, digesting, JSON state, and JSONL event log
- `harness/git_ops.py` — isolated worktrees, merge lock, protected-path globs, rebase/fast-forward merge, and revert
- `harness/loop.py` — pre-build ticket review + build -> check -> cross-model review -> post-rebase verify -> merge loop
- `harness/board.py` + `harness/static/index.html` — 3-page Mission Control UI + artifact/diff API
- `harness/cli.py` — `harness` CLI entry point
- `docs/visual-guide.html` — standalone interactive architecture guide (open directly in any browser)
- `skills/minimal-code/SKILL.md` — open-standard minimal-code / YAGNI coding discipline skill

## License

MIT — see [LICENSE](LICENSE).
