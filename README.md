# agent-harness

A thin, vendor-agnostic, project-agnostic orchestration harness and Mission Control for working with AI coding agents.

Zero runtime dependencies (Python 3.11+ stdlib only). Works with **any** git repository and **any** CLI agent (**Gemini**, **Claude**, **Codex**, **Cursor**, or any custom shell command).

## Lifecycle at a glance

```mermaid
flowchart LR
    S1["1. Co-Work"] --> S2["2. Draft Ticket"]
    S2 --> TR{"2a. Ticket Review"}
    TR -. "REVISE" .-> S2
    TR -- "PASS" --> S3["3. Ready"]
    S3 --> S4["4. Build + PR"]
    S4 --> C5a{"5a. Checks"}
    C5a -. "fail" .-> S4
    C5a -- "ok" --> R5c{"5c. Code Review"}
    R5c -. "FIX" .-> S4
    R5c -- "PASS" --> G6{"6. Gate"}
    G6 -- "auto" --> M1["Merge"]
    G6 -- "protected" --> M2["Human Approval"]
    M2 --> M1
```

## Philosophy

- **Best code is the code you didn't write.** Small stdlib-only core + single-file HTML/CSS/JS UI. Git worktrees, deterministic project checks, and protected paths are the safety boundary — no security theater.
- **One adapter file per project (`harness.toml`).** Zero project names, languages, or frameworks inside the harness.
- **True multi-model, multi-vendor.** Roles map to capability tiers (`build`, `review`, `fast`) resolved to whatever runners/models you configure. Cross-review enforces a different `(runner, model)` than the builder.
- **Observability, not bureaucracy.** Spend, check durations, and categorized review findings log to `.harness/events.jsonl`, and every reviewed task writes a two-part summary to `.harness/summaries/<id>.md`. Reviews cap at `review.max_rounds` (default `3`) and pause for a human on protected paths, unresolved blockers, or explicit `needs-human` states.

## Quick start

```bash
pip install -e ".[dev]"
pytest -q                                        # fast end-to-end suite with mock shell runner

# Inside any target git repository:
harness init                                     # creates a starter harness.toml
harness doctor                                   # verifies git, runners on PATH, checks
harness task new "Add retry backoff" --brief B-001 --review
harness task review T-001 --revise               # pre-build ticket review + auto-revise loop
harness task ready T-001
harness run T-001                                # worktree -> build -> checks -> review -> merge
harness tick                                     # advance draft (if auto_revise) & ready tasks
harness pause                                    # stop all automated pickups
harness board                                    # Mission Control at http://127.0.0.1:8765/
```

## How the loop works

1. **Human + Agent co-work & draft ticket:** Create `tasks/T-<NNN>.md` with the standard two-part template (human-readable top + collapsible `Agent Context`, see [`docs/templates/ticket.md`](docs/templates/ticket.md)).
2. **Pre-build ticket review & revise loop (optional):** When `review.require_ticket_review = true`, `harness task ready`, `harness run`, and `harness task review` validate the ticket template and run a read-only reviewer against the repo before spending builder tokens. Enable `review.auto_revise_ticket = true` (or run `harness task review <id> --revise`) to route `VERDICT: REVISE` findings back to a scoped ticket reviser for up to `review.ticket_max_rounds` (default `2`) rounds; `harness tick` can then auto-advance passing `draft` tasks to `ready`. Editing a task invalidates its SHA-256 digest automatically.
3. **Isolated worktree:** Creates `task/<id>` in `project.worktree_dir` off `project.focus_branch` so your main checkout stays clean.
4. **Build + PR summary + deterministic checks:** Runs `[tiers.build]`, verifies commits exist and the worktree is clean, then runs enabled `[[checks]]` (passing `[loop.env]` and `HARNESS_ARTIFACTS_DIR`). Fast static checks with `continue_on_fail = true` batch their failures together; heavy checks stop early. Writes a two-part PR / change summary to `.harness/summaries/<id>.md` ([`docs/templates/pr.md`](docs/templates/pr.md)). When `[pr].enabled = true`, pushes `task/<id>` (`--force-with-lease`) and opens or updates a **Draft PR** via `gh` using `.harness/summaries/<id>.md` as `--body-file`.
5. **Cross-model code review:** Runs `[tiers.review]` read-only against the diff and task spec ([`docs/review-rubrics.md`](docs/review-rubrics.md)). On `VERDICT: FIX`, blockers route straight back to the builder, and follow-up rounds focus only on prior blockers (updating the PR on each green round when `[pr].enabled = true`). Never auto-merges unreviewed fixes after hitting `review.max_rounds`. Once review passes with `[pr].enabled = true`, refreshes the summary and marks the Draft PR **Ready for Review** (`gh pr ready`).
6. **Protected-path gate & merge:** Any diff matching `[protected].paths` (or `pr.auto_merge = false` in PR mode) pauses cleanly in `needs-human` with its PR summary (and PR link, if enabled) until you approve via Mission Control or `harness task approve <id>`. Otherwise, in default local mode it acquires `merge.lock`, rebases onto `focus_branch`, re-runs checks if the base moved, fast-forwards `focus_branch`, updates `.harness/summaries/<id>.md` with the landed commit, and removes the worktree; in PR mode (`[pr].enabled = true` and `pr.auto_merge = true`) it merges via `gh pr merge` (`--squash` / `--rebase` / `--merge`), refreshes the summary, and cleans up the worktree. Supports one-command `harness revert <id>` for local fast-forward merges.

## Mission Control (`harness board`)

Localhost-only (`127.0.0.1`) 3-tab dashboard with same-origin POST protection:
- **Mission Control:** Live pipeline columns, Needs You queue, brief progress bars, Run / Approve / Park / Revert controls, and pause toggle.
- **Tasks:** Grouped by brief with live search, `Review Ticket` action on drafts, ticket-review badge and inline findings card, clickable `PR #N` link (when PR-backed), two-part **PR / Change Summary** (with collapsible `Agent Context`), syntax-colored git diff, and a visual Evidence Strip + full-screen keyboard lightbox for `.png`/`.webp`/`.mp4` artifacts dropped in `$HARNESS_ARTIFACTS_DIR`.
- **System:** Runner availability, capability tiers, PR automation status (`on`/`off`), protected globs, configured checks, and recent `events.jsonl` entries.

## Project configuration (`harness.toml`)

Run `harness init` to generate a starter file. Key sections:
- `[project]` — `name`, `focus_branch`, `worktree_dir`, `tasks_dir`, `state_dir`, `docs`
- `[protected]` — `paths` globs requiring human approval before merge
- `[loop]` / `[loop.env]` — `concurrency`, `build_max_attempts`, `gpu_checks_enabled`, and environment variables passed to builders/checks
- `[review]` — `max_rounds`, `require_different`, `require_ticket_review`, `ticket_max_rounds`, `auto_revise_ticket`, `ticket_rules`
- `[pr]` — optional automated GitHub PR lifecycle via `gh` CLI (default off; run one-time `gh auth login`, verified by `harness doctor`):
  - `enabled` (`false`) — enable push -> Draft PR -> Ready -> merge lifecycle
  - `command` (`"gh"`) — PR CLI executable (override for custom wrapper or mock in tests)
  - `remote` (`"origin"`) — git remote to push `task/<id>` branches to
  - `draft` (`true`) — open PRs as draft during review and mark ready after review passes
  - `auto_merge` (`true`) — auto-merge non-protected passing PRs (`false` pauses in `needs-human` with the ready PR URL)
  - `merge_method` (`"squash"`) — one of `"squash"`, `"rebase"`, or `"merge"`
  - `delete_branch` (`true`) — pass `--delete-branch` to `gh pr merge`
- `[runners.<name>]` & `[tiers.<role>]` — `gemini`, `claude`, `codex`, `cursor`, or custom `shell` templates
- `[[checks]]` — `name`, `command`, `cwd`, `timeout_s`, `gpu`, `continue_on_fail`

## Templates, Rubrics & Guides

- [`docs/templates/ticket.md`](docs/templates/ticket.md) — Two-part ticket template (`Summary` / `Source` / `Done when` / `Out of scope` + collapsible `Agent Context`), checklist, and filled example
- [`docs/templates/pr.md`](docs/templates/pr.md) — Two-part PR / change summary template written to `.harness/summaries/<id>.md` and copyable to GitHub PRs
- [`docs/review-rubrics.md`](docs/review-rubrics.md) — Ticket Reviewer vs. Code Reviewer rubrics, categories, verdicts, and re-review rules
- [`docs/visual-guide.html`](docs/visual-guide.html) — Standalone interactive architecture guide (open directly in any browser)

## Layout

- `harness/config.py` — loads and validates `harness.toml` + starter template
- `harness/runners.py` — vendor-agnostic CLI adapters (`gemini`, `claude`, `codex`, `cursor`, `shell`) + cost/output unwrapping
- `harness/tasks.py` — Markdown task files with TOML frontmatter, template validation, digesting, PR summary rendering (`.harness/summaries/<id>.md`), JSON state, and JSONL event log
- `harness/git_ops.py` — isolated worktrees, branch push (`--force-with-lease`), merge lock, protected-path globs, rebase/fast-forward merge, and revert
- `harness/pr_ops.py` — opt-in GitHub PR lifecycle adapter (`gh auth status`, `pr create --draft`, `pr edit`, `pr ready`, `pr merge`)
- `harness/loop.py` — pre-build ticket review/revise loop + build -> check -> cross-model review -> PR summary / PR lifecycle -> post-rebase verify -> merge loop
- `harness/board.py` + `harness/static/index.html` — 3-page Mission Control UI + diff/summary/artifact API
- `harness/cli.py` — `harness` CLI entry point
- `skills/minimal-code/SKILL.md` — open-standard minimal-code / YAGNI coding discipline skill

## License

MIT — see [LICENSE](LICENSE).
