# agent-harness

Run AI coding agents against any git repo with isolated worktrees, deterministic checks, cross-model code review, and a local web dashboard.

Zero runtime dependencies (Python 3.11+ stdlib only). Works with **Gemini**, **Claude**, **Codex**, **Cursor**, or any custom CLI command.

## How a task moves

![agent-harness task lifecycle](docs/lifecycle.svg)

*(Full CLI flags, state/gate semantics, and `harness.toml` defaults live in [`docs/reference.md`](docs/reference.md). Curated empirical benchmarks, our `asset-foundry` hillclimb case study, and the evidence-first standard live in [`docs/evidence/`](docs/evidence/README.md). For an interactive walkthrough, open [`docs/visual-guide.html`](docs/visual-guide.html) in a browser.)*

## Design rules

- **Project-agnostic.** Repo specifics (branches, checks, evals, protected paths) live in that repo's `harness.toml`.
- **Vendor-neutral.** Capability tiers (`build`, `review`, `fast`, `eval`) map to whichever CLI and model pools you configure. Cross-review dynamically excludes the actual `(runner, model)` that built the task.
- **Simple safety boundary.** Isolated worktrees, deterministic checks, and `[protected]` human approval gates. No runtime policing or hidden state.
- **Work comes from you.** Automated follow-ups stop at `proposed` or `draft` — nothing enters `ready` without human approval.

## Quick start

```bash
pip install -e ".[dev]"
pytest -q

# Inside any target git repository (see skills/repo-setup/SKILL.md for full onboarding):
harness init                                # creates harness.toml and flags setup gaps
harness doctor                              # verify git, .gitignore, docs, runners, tiers, cooldowns, evals
# Update harness.toml, add .harness/ to .gitignore, and commit setup, then:
harness task new "Add retry backoff"
# Edit tasks/T-001.md (replace template placeholders), then:
harness task ready T-001
harness run T-001                           # worktree -> build -> checks -> review -> gate -> merge
harness tick                                # recover crashed runs & advance ready tasks up to concurrency
harness inbox                               # plain-English decision cards for needs-human & draft tasks
harness task show T-001                     # full decision card, diff stat, verification & next command
harness task request-changes T-001 --feedback "Handle zero delay" --rerun
harness task land T-001                     # resume an existing worktree at Stage 4 (checks -> review -> merge)
harness board                               # Mission Control at http://127.0.0.1:8765/ (port in harness.toml)
```

## The loop, step by step

1. **Draft a ticket** (`tasks/T-NNN.md`): Short human-readable summary on top, collapsible `Agent Context` underneath ([`docs/templates/ticket.md`](docs/templates/ticket.md)).
2. **Pre-build ticket review** *(optional)*: Checks the template (and optional `## Eval Plan`) and inspects the repo before spending builder tokens. With `auto_revise_ticket = true`, fixes spec issues automatically up to `ticket_max_rounds`. Any edit invalidates the cached pass via SHA-256.
3. **Build in a worktree**: Creates branch `task/<id>` off `focus_branch` so your main checkout stays untouched. Invocations route through `[tiers.build]` (`fallback` or `alternate` pools with `.harness/cooldowns.json` quota failover). On `harness tick`, dead worker locks in `running`/`review` are recovered into `needs-human` (`infra`).
4. **Deterministic checks & PR**: Runs `[[checks]]` from `harness.toml` plus any task-specific checks, passing `HARNESS_ARTIFACTS_DIR` for visual evidence. Writes a change summary to `.harness/summaries/<id>.md` and optionally opens/updates a GitHub Draft PR (`[pr].enabled = true`). `harness task land <id>` enters directly here for an already-committed worktree.
5. **Cross-model code review**: Read-only review of the diff on `[tiers.review]` ([`docs/review-rubrics.md`](docs/review-rubrics.md)), dynamically excluding the builder's `(runner, model)`. Blockers loop back to the builder; follow-up rounds check only prior blockers. Caps at `review.max_rounds` and pauses in `needs-human` (`escalation`) instead of merging unreviewed code.
6. **Eval, gate & merge**: Runs any configured inline eval probe, then checks `[protected].paths`, `visual_gate_paths` / `human_gate`, and the eval verdict (`regressed`, `invalid-eval`, or `not-comparable`). Approvable gates (`protected`, `visual`, `manual`, `eval`, or dirty primary `checkout`) pause in `needs-human` and merge on `harness task approve <id>` (re-anchoring the baseline for `regressed` / `not-comparable`). Fix-first pauses (`escalation`, `infra`) block plain `approve` unless `--force` is passed — use `harness task request-changes <id> --feedback "..."` (sends feedback back to Stage 3) or re-run. Ungated tasks rebase, re-verify if base moved, merge (local fast-forward or `gh pr merge`), and remove the worktree. Local merges can be undone with `harness revert <id>` (moves task to `parked`).

## Human triage (`harness inbox` & `task show`)

- **`harness inbox`** prints scannable, plain-English decision cards for `needs-human` (first) and `draft` tasks grouped by `brief`, showing verification status, diff stat, what `approve` will do, and exact next commands.
- **`harness task show <id>`** renders the full decision card for any task, including `Done when` criteria, dependency status, review findings, recorded `human_feedback`, and links to the ticket, summary, and PR.

## Multi-runner routing & quota failover (`[tiers.*]`)

- Configure a primary candidate plus `fallbacks = [{ runner = "...", model = "..." }, ...]` on any tier (`build`, `review`, `fast`, `eval`), and optionally set `strategy = "alternate"` to rotate primary candidates across consecutive task IDs.
- High-signal quota/rate-limit errors record a UTC reset window in `.harness/cooldowns.json` (clamped to `[60s, 24h]`, default `30m`), log `runner.fallback`, and automatically fail over to the next active candidate. View active cooldowns with `harness doctor`.

```toml
[tiers.build]
runner = "gemini"
model = "pro"
strategy = "alternate"
fallbacks = [{ runner = "claude", model = "sonnet" }]
```

## Evals & self-improvement memory *(optional, off by default)*

- **Deterministic evals (`[[evals]]` + `[eval]`):** Run repo-defined metric scripts (reading `HARNESS_EVAL_OUT`) standalone via `harness eval --suite <name> [--baseline]`, post-merge on a single task via `harness eval --suite <name> --task T-001`, or inline at Stage 6 (`inline = true`). Regressions, broken evals, and `not-comparable` results pause the merge for human review; baselines advance only on `improved` or human-approved `regressed` / `not-comparable`. See [`skills/eval-design/SKILL.md`](skills/eval-design/SKILL.md).
- **Self-improvement memory (`[ledger]` + `[self_improve]`):** Appends merged task outcomes, eval deltas, and process metrics to `ledger.jsonl` (model-agnostic, survives model swaps). Include `## Eval Plan` (`- Hypothesis: ...`) in tickets to record `predicted_outcome`. Run `harness ledger reflect` asynchronously to classify flagged regressions/retries under recurring `problem_key`s, quarantine noisy runs with `harness ledger invalidate`, or promote proposals into `draft` tickets with `harness ledger promote`.
- **Cross-repo rollup:** Set `HARNESS_SHARED_LEDGER=/path/to/shared.jsonl` to aggregate structured-only metrics (zero private prose or repo names) across repos via `harness ledger shared-summary`.

## Mission Control (`harness board`)

Localhost-only (`127.0.0.1`) web UI with same-origin POST protection:
- **Mission Control:** Live pipeline columns, Needs You approvals, Request Changes feedback, Improvement Proposals (Promote / Dismiss), and pause toggle.
- **Tasks:** Searchable list, ticket review findings, PR summaries, syntax-colored diffs, and a visual Evidence Strip with lightbox.
- **System:** Runner status, capability tiers, configured checks, recent ledger entries (with Invalidate), and `events.jsonl` tail.

## Configuration (`harness.toml`)

See [`docs/reference.md`](docs/reference.md#3-configuration-schema-harnesstoml) for every key, default, and validation rule.

| Section | Key highlights |
| --- | --- |
| `[project]` | `name`, `focus_branch`, `worktree_dir`, `tasks_dir`, `state_dir`, `docs` |
| `[protected]` | `paths` globs requiring human approval before merge |
| `[loop]` / `[loop.env]` | `concurrency`, `build_max_attempts`, `agent_timeout_s`, `gpu_checks_enabled`, shared env vars |
| `[review]` | `max_rounds`, `require_different`, `visual_gate_paths`, `require_ticket_review`, `ticket_max_rounds`, `auto_revise_ticket`, `ticket_rules` |
| `[board]` | `port` (`8765`, bound to `127.0.0.1`) |
| `[pr]` | Optional PR lifecycle (`enabled`, `command`, `remote`, `draft`, `auto_merge`, `merge_method`, `delete_branch`) |
| `[runners.*]` / `[tiers.*]` | CLI adapters (`kind`, `command`, `args`, `env_drop`) and tier pools (`runner`, `model`, `strategy`, `fallbacks`) |
| `[[checks]]` | `name`, `command`, `cwd`, `timeout_s`, `gpu`, `continue_on_fail` |
| `[eval]` / `[[evals]]` | `[eval]` (`enabled`, `require_eval_plan`, `soft_gate_on_regression`) + suites (`name`, `command`, `cwd`, `timeout_s`, `min_samples`, `gpu`, `inline`, `[evals.metrics]`) |
| `[ledger]` / `[self_improve]` | `[ledger]` (`enabled`, `path`, `reflect_on_review_rounds`) + `[self_improve]` (`mode`, `max_depth`) |

*Runner permission defaults:* Claude write steps default to `--permission-mode auto` (in headless `-p` mode, classifier-blocked actions exit non-zero instead of hanging); read-only steps pass no permission flag. On setups/plans without auto mode, opt out via `[runners.claude]` `args = ["--permission-mode", "bypassPermissions"]`. Explicit `--permission-mode` / `--dangerously-skip-permissions` (Claude) or `--approval-mode` / `--yolo` (Gemini) flags in `args` are always preserved.

## Repo layout

- `harness/config.py` — `harness.toml` loader, validation, and starter template
- `harness/runners.py` — CLI adapters (`gemini`, `claude`, `codex`, `cursor`, `shell`)
- `harness/routing.py` — alternating tier pools, quota detection, failover, and `.harness/cooldowns.json`
- `harness/tasks.py` — Markdown/TOML tasks, template checks, digests, PR summaries, state & event log
- `harness/cards.py` — plain-English decision cards (`harness inbox`, `harness task show`)
- `harness/ticket_review.py` — pre-build ticket review and scoped auto-revise loop
- `harness/git_ops.py` & `harness/pr_ops.py` — worktrees, merge/task locks, protected globs, rebase/FF, and `gh` PR adapter
- `harness/eval_gate.py` — deterministic eval runner, baselines, inline probe, and isolated task eval
- `harness/ledger.py` & `harness/reflect.py` — append-only memory, folding, proposals, and async reflector
- `harness/loop.py` — task runner, `land_task`, `request_changes`, crash recovery, and `tick` scheduler
- `harness/board.py` & `harness/static/index.html` — Mission Control server and UI
- `harness/cli.py` — `harness` CLI
- `skills/` — [`repo-setup`](skills/repo-setup/SKILL.md), [`minimal-code`](skills/minimal-code/SKILL.md), and [`eval-design`](skills/eval-design/SKILL.md)
- `docs/` — [`lifecycle.svg`](docs/lifecycle.svg), [`reference.md`](docs/reference.md), [`evidence/`](docs/evidence/README.md), [`templates/ticket.md`](docs/templates/ticket.md), [`templates/pr.md`](docs/templates/pr.md), [`review-rubrics.md`](docs/review-rubrics.md), [`visual-guide.html`](docs/visual-guide.html)

## License

MIT — see [LICENSE](LICENSE).
