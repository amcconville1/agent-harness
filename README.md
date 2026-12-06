# agent-harness

Run AI coding agents against any git repo with isolated worktrees, deterministic checks, cross-model code review, and a local web dashboard.

Zero runtime dependencies (Python 3.11+ stdlib only). Works with **Gemini**, **Claude**, **Codex**, **Cursor**, or any custom CLI command.

## How a task moves

![agent-harness task lifecycle](docs/lifecycle.svg)

*(For a full interactive walkthrough, open [`docs/visual-guide.html`](docs/visual-guide.html) in a browser.)*

## Design rules

- **Project-agnostic.** Repo specifics (branches, checks, evals, protected paths) live in that repo's `harness.toml`.
- **Vendor-neutral.** Capability tiers (`build`, `review`, `fast`, `eval`) map to whichever CLI and model you configure. Cross-review requires a different `(runner, model)` than the builder.
- **Simple safety boundary.** Isolated worktrees, deterministic checks, and `[protected]` human approval gates. No runtime policing or hidden state.
- **Work comes from you.** Automated follow-ups stop at `proposed` or `draft` — nothing enters `ready` without human approval.

## Quick start

```bash
pip install -e ".[dev]"
pytest -q

# Inside any target git repository (see skills/repo-setup/SKILL.md for full onboarding):
harness init                                # creates harness.toml and flags setup gaps
harness doctor                              # verify git, .gitignore, docs, runners, tiers, and evals
# Update harness.toml, add .harness/ to .gitignore, and commit setup, then:
harness task new "Add retry backoff"
# Edit tasks/T-001.md (replace template placeholders), then:
harness task ready T-001
harness run T-001                           # worktree -> build -> checks -> review -> gate -> merge
harness tick                                # advance ready tasks up to concurrency limit
harness board                               # Mission Control at http://127.0.0.1:8765/ (port in harness.toml)
```

## The loop, step by step

1. **Draft a ticket** (`tasks/T-NNN.md`): Short human-readable summary on top, collapsible `Agent Context` underneath ([`docs/templates/ticket.md`](docs/templates/ticket.md)).
2. **Pre-build ticket review** *(optional)*: Checks the template and inspects the repo before spending builder tokens. With `auto_revise_ticket = true`, fixes spec issues automatically up to `ticket_max_rounds`. Any edit invalidates the cached pass via SHA-256.
3. **Build in a worktree**: Creates branch `task/<id>` off `focus_branch` so your main checkout stays untouched.
4. **Deterministic checks**: Runs `[[checks]]` from `harness.toml` plus any task-specific checks, passing `HARNESS_ARTIFACTS_DIR` for visual evidence. Writes a change summary to `.harness/summaries/<id>.md` and optionally opens/updates a GitHub Draft PR (`[pr].enabled = true`).
5. **Cross-model code review**: Read-only review of the diff on `[tiers.review]` ([`docs/review-rubrics.md`](docs/review-rubrics.md)). Blockers loop back to the builder; follow-up rounds check only prior blockers. Caps at `review.max_rounds` and pauses for a human instead of merging unreviewed code.
6. **Gate & merge**: Runs any configured inline eval probe, then checks `[protected].paths`, `visual_gate_paths`, and the eval verdict (`regressed`, `invalid-eval`, or `not-comparable`) together. If any gate fires, the task pauses in `needs-human` for one-click approval (`harness task approve <id>`). Approving a `not-comparable` eval re-anchors its baseline to the merged commit. Otherwise it rebases, re-verifies if base moved, merges (local fast-forward or `gh pr merge`), and removes the worktree. A local merge refused because the primary checkout has uncommitted tracked changes pauses as `checkout` and resumes with a plain `harness task approve <id>` once the checkout is clean. Local merges can be undone with `harness revert <id>`.

## Evals & self-improvement memory *(optional, off by default)*

- **Deterministic evals (`[[evals]]` + `[eval]`):** Run repo-defined metric scripts (reading `HARNESS_EVAL_OUT`) standalone via `harness eval --suite <name> [--baseline]`, post-merge on a single task via `harness eval --suite <name> --task T-001`, or inline at Stage 6 (`inline = true`). Regressions, broken evals, and `not-comparable` results (the baseline commit is no longer in the branch history) pause the merge for human review. Baselines advance only on `improved` or human-approved `regressed` / `not-comparable`, so approving a `not-comparable` result re-anchors the baseline. See [`skills/eval-design/SKILL.md`](skills/eval-design/SKILL.md).
- **Self-improvement memory (`[ledger]` + `[self_improve]`):** Appends merged task outcomes, eval deltas, and process metrics to `ledger.jsonl` (model-agnostic, survives model swaps). Include `## Eval Plan` (`- Hypothesis: ...`) in tickets to record `predicted_outcome`. Run `harness ledger reflect` asynchronously to classify flagged regressions/retries under recurring `problem_key`s, quarantine noisy runs with `harness ledger invalidate`, or promote proposals into `draft` tickets with `harness ledger promote`.
- **Cross-repo rollup:** Set `HARNESS_SHARED_LEDGER=/path/to/shared.jsonl` to aggregate structured-only metrics (zero private prose or repo names) across repos via `harness ledger shared-summary`.

## Mission Control (`harness board`)

Localhost-only (`127.0.0.1`) web UI with same-origin POST protection:
- **Mission Control:** Live pipeline columns, Needs You approvals, Improvement Proposals (Promote / Dismiss), and pause toggle.
- **Tasks:** Searchable list, ticket review findings, PR summaries, syntax-colored diffs, and a visual Evidence Strip with lightbox.
- **System:** Runner status, capability tiers, configured checks, recent ledger entries (with Invalidate), and `events.jsonl` tail.

## Configuration (`harness.toml`)

| Section | Purpose |
| --- | --- |
| `[project]` | `name`, `focus_branch`, `worktree_dir`, `tasks_dir`, `state_dir`, `docs` |
| `[protected]` | `paths` globs requiring human approval before merge |
| `[loop]` / `[loop.env]` | `concurrency`, `build_max_attempts`, `gpu_checks_enabled`, shared env vars |
| `[review]` | `max_rounds`, `require_different`, `require_ticket_review`, `auto_revise_ticket`, `visual_gate_paths` |
| `[pr]` | Optional GitHub PR lifecycle via `gh` (`enabled`, `draft`, `auto_merge`, `merge_method`) |
| `[eval]` / `[[evals]]` | Optional deterministic eval suites (`command`, `min_samples`, `[evals.metrics]`, `inline`) |
| `[ledger]` / `[self_improve]` | Optional post-merge memory (`ledger.jsonl`), reflection threshold, and proposal depth cap |
| `[runners.*]` / `[tiers.*]` | CLI adapters (`gemini`, `claude`, `codex`, `cursor`, `shell`) mapped to roles |
| `[[checks]]` | `name`, `command`, `cwd`, `timeout_s`, `gpu`, `continue_on_fail` |

*Runner permission defaults:* Claude write steps default to `--permission-mode auto` (in headless `-p` mode, classifier-blocked actions exit non-zero instead of hanging); read-only steps pass no permission flag. On setups/plans without auto mode, opt out via `[runners.claude]` `args = ["--permission-mode", "bypassPermissions"]`. Explicit `--permission-mode` / `--dangerously-skip-permissions` (Claude) or `--approval-mode` / `--yolo` (Gemini) flags in `args` are always preserved.

## Repo layout

- `harness/config.py` — `harness.toml` loader, validation, and starter template
- `harness/runners.py` — CLI adapters (`gemini`, `claude`, `codex`, `cursor`, `shell`)
- `harness/tasks.py` — Markdown/TOML tasks, template checks, digests, PR summaries, state & event log
- `harness/ticket_review.py` — pre-build ticket review and scoped auto-revise loop
- `harness/git_ops.py` & `harness/pr_ops.py` — worktrees, merge lock, protected globs, rebase/FF, and `gh` PR adapter
- `harness/eval_gate.py` — deterministic eval runner, baselines, inline probe, and isolated task eval
- `harness/ledger.py` & `harness/reflect.py` — append-only memory, folding, proposals, and async reflector
- `harness/loop.py` — task runner and `tick` scheduler
- `harness/board.py` & `harness/static/index.html` — Mission Control server and UI
- `harness/cli.py` — `harness` CLI
- `skills/` — [`repo-setup`](skills/repo-setup/SKILL.md), [`minimal-code`](skills/minimal-code/SKILL.md), and [`eval-design`](skills/eval-design/SKILL.md)
- `docs/` — [`templates/ticket.md`](docs/templates/ticket.md), [`templates/pr.md`](docs/templates/pr.md), [`review-rubrics.md`](docs/review-rubrics.md), [`visual-guide.html`](docs/visual-guide.html)

## License

MIT — see [LICENSE](LICENSE).
