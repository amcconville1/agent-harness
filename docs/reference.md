# agent-harness Technical Reference

Concise reference for the CLI, task state machine, human gates, `harness.toml` schema, and `.harness/` state layout. See [README.md](../README.md) for the high-level overview and [`docs/lifecycle.svg`](lifecycle.svg) for the visual flow.

## 1. CLI Commands & Flags

Global flag (accepted before any subcommand):

- `--project <path>` — Path to the target project root containing `harness.toml` (defaults to searching upward from cwd).

### Core & Triage

| Command | Flags | Purpose |
| --- | --- | --- |
| `harness init [path]` | `--name <name>`, `--force` | Create starter `harness.toml` and report setup warnings. |
| `harness doctor` | — | Verify git repo, `.gitignore`, docs, runners, tiers, active cooldowns, checks, eval protection, and PR CLI auth. |
| `harness status` | — | Show paused/active state and one-line status for every task. |
| `harness inbox` | — | Render plain-English decision cards for `needs-human` (first) and `draft` tasks, grouped by `brief`. |
| `harness run <id>` | `--approve-protected`, `--force` | Run one task end-to-end (`--force` bypasses `done` guard and required ticket review). |
| `harness tick` | — | Recover crashed tasks, optionally auto-revise `draft` tickets, and run `ready` tasks with met `depends_on` up to `loop.concurrency`. |
| `harness pause` / `resume` | — | Toggle `.harness/paused` to stop or resume automated `tick` pickups. |
| `harness revert <id>` | — | Revert `<id>`'s `landed_commit` on `focus_branch` and move the task to `parked`. |
| `harness board` | — | Start the localhost-only (`127.0.0.1`) Mission Control web UI on `[board].port`. |

### Task Management (`harness task ...`)

| Subcommand | Flags | Purpose |
| --- | --- | --- |
| `task new <title>` | `--brief`, `--body`, `--depends-on` *(repeat)*, `--check` *(repeat)*, `--human-gate <visual\|manual>`, `--eval <suite\|none>`, `--ready`, `--review`, `--force` | Scaffold `tasks/T-NNN.md` (optionally run ticket review or mark `ready`). |
| `task list` | — | Alias for `harness status`. |
| `task show <id>` | — | Render the full decision card (brief, links, summary, `Done when`, dependencies, checks, review/eval verification, diff stat, feedback, next command). |
| `task review <id>` | `--revise`, `--ready` | Run pre-build template + codebase ticket review (`--revise` runs scoped auto-revise; `--ready` marks `ready` on `PASS`). |
| `task ready <id>` | `--force` | Mark task `ready` (runs ticket review first when `require_ticket_review = true`, unless `--force` or digest already passed). |
| `task park <id>` | — | Move task to `parked`. |
| `task approve <id>` | `--force` | Approve a `needs-human` gate and merge (`--force` overrides non-`needs-human` or `escalation`/`infra` pauses). |
| `task land <id>` | `--approve-protected` | Resume an existing worktree at Stage 4 (checks → PR → code review → gate → merge) without re-running the builder. |
| `task request-changes <id>` | `--feedback <text>` *(required)*, `--rerun` | Append human feedback, move task back to `ready`, and optionally invoke `run` immediately (`--rerun`). |

### Evals & Self-Improvement Ledger

| Command | Flags | Purpose |
| --- | --- | --- |
| `harness eval` | `--suite <name>` *(required)*, `--task <id>`, `--baseline`, `--label <text>` | Run an `[[evals]]` suite standalone, save a clean-tree baseline (`--baseline`), or isolate a merged task commit vs parent (`--task`; mutually exclusive with `--baseline`). |
| `harness ledger list` | `--verdict <v>` | List folded ledger entries (optionally filtered by eval verdict). |
| `harness ledger summary` | `--out <path>` | Print (or write) a Markdown summary of ledger runs, regressions, and recurring problems. |
| `harness ledger invalidate <id>` | `--reason <text>` *(required)* | Append an invalidation tombstone so noisy runs do not affect summaries or reflection. |
| `harness ledger reflect` | — | Run the async reflector on flagged ledger entries to classify `problem_key`s and propose follow-ups. |
| `harness ledger proposals` | `--all` | List open improvement proposals (`--all` includes promoted/dismissed). |
| `harness ledger promote <id>` | `--ready` | Promote a proposal into a `draft` (or `--ready`) ticket file. |
| `harness ledger dismiss <id>` | `--reason <text>` | Mark a proposal `dismissed`. |
| `harness ledger shared-summary` | `--path <path>` | Summarize a cross-repo structured ledger (falls back to `HARNESS_SHARED_LEDGER`). |

---

## 2. Task States & Human Gates

### Task Statuses

| Status | Meaning | Typical transitions |
| --- | --- | --- |
| `draft` | Ticket authored, not queued for builds. | `task ready` / `tick` auto-revise → `ready`; `task park` → `parked`. |
| `ready` | Queued for execution once all `depends_on` tasks are `done`. | `run` / `tick` → `running`; `task park` → `parked`. |
| `running` | Builder or checks executing in worktree `task/<id>`. | Checks green → `review` (or Stage 6 merge → `done`); failure/quota/crash → `needs-human`. |
| `review` | Read-only cross-model code review running on the diff. | `VERDICT: PASS` → Stage 6 (`done` or `needs-human`); `VERDICT: FIX` → `running` (until `max_rounds`). |
| `needs-human` | Paused for human decision (`gate_reason` explains why). | `task approve` → `done`; `task request-changes` → `ready`; `run` / `task land` → `running`; `task park` → `parked`. |
| `done` | Merged onto `focus_branch` (worktree removed). | `harness revert` → `parked`; `run --force` → `running`. |
| `parked` | Deferred or reverted; skipped by `tick`. | `task ready` → `ready`. |

### Human Gate Reasons (`gate_reason`)

Post-review gate evaluation checks `protected` → `visual` / `manual` → `eval` (and appends eval details to `note` if an eval gate fires alongside another gate). Local merges also check primary checkout cleanliness (`checkout`).

| `gate_reason` | Trigger | Plain `task approve <id>` | `--force` / Recommended Action |
| --- | --- | --- | --- |
| `protected` | Diff matches `[protected].paths`. | **Merges** (re-verifies if base moved; advances eval baseline if applicable). | — |
| `visual` | Diff matches `[review].visual_gate_paths`, or ticket sets `human_gate = "visual"` (or `true`). | **Merges** (review artifacts on Mission Control or `task show` first). | — |
| `manual` | Ticket sets `human_gate = "manual"`, or `[pr].enabled = true` with `auto_merge = false`. | **Merges** (local FF or `gh pr merge`). | — |
| `eval` | Inline eval returned `regressed`, `invalid-eval`, or `not-comparable` (`soft_gate_on_regression = true`). | **Merges**; re-anchors suite baseline for `regressed` / `not-comparable` (never `invalid-eval`). | Fix regression via `task request-changes` if unintended. |
| `checkout` | Local FF refused because primary repo has uncommitted tracked changes. | **Retries rebase + FF** once primary checkout is clean (does *not* approve eval regressions). | Commit/stash tracked edits in primary checkout, then `task approve <id>`. |
| `escalation` | Exhausted `build_max_attempts` or `review.max_rounds`, dirty worktree, empty diff, ticket/PR/rebase failure, or `task land` red check/review. | **Blocked** (refused without `--force`). | Fix with `task request-changes <id> --feedback "..."` or `run`/`land`; use `approve --force` only to override intentionally. |
| `infra` | Quota/rate-limit exhaustion across all tier candidates, reviewer crash/timeout/read-only violation, or crashed worker recovered by `tick`. | **Blocked** (refused without `--force`). | Re-run with `harness run <id>` (or `task land <id>` if commits are ready); `--force` overrides. |

---

## 3. Configuration Schema (`harness.toml`)

### Core Project, Loop, Review, Board & PR

| Section | Key | Default | Notes |
| --- | --- | --- | --- |
| `[project]` | `name` | *(required)* | Project display name. |
| | `focus_branch` | `"main"` | Base and merge target branch. |
| | `worktree_dir` | `"../<name>-worktrees"` | Directory holding per-task git worktrees. |
| | `tasks_dir` | `"tasks"` | Directory holding `T-NNN.md` ticket files. |
| | `state_dir` | `".harness"` | Local runtime state directory (should be gitignored). |
| | `docs` | `["AGENTS.md"]` | Repo docs referenced in agent prompts and checked by `doctor`. |
| `[protected]` | `paths` | `["harness.toml", "AGENTS.md"]` | Repo-relative globs (`*`, `?`, `**`) that trigger the `protected` gate. |
| `[loop]` | `concurrency` | `2` | Max tasks advanced concurrently by `harness tick` (min `1`). |
| | `build_max_attempts` | `3` | Max build/check failure attempts per `run` (min `1`). |
| | `agent_timeout_s` | `1800` | Per-invocation agent CLI timeout in seconds (min `10`). |
| | `gpu_checks_enabled` | `false` | Enables `[[checks]]` and `[[evals]]` entries with `gpu = true`. |
| `[loop.env]` | `<KEY>` | `{}` | String env vars injected into agent, check, and eval subprocesses. |
| `[review]` | `max_rounds` | `3` | Max post-check code review rounds before `escalation` (min `1`). |
| | `require_different` | `true` | Requires reviewer `(runner, model)` to differ from the actual builder. |
| | `visual_gate_paths` | `[]` | Globs that pause in `needs-human` (`visual`) after checks + review pass. |
| | `require_ticket_review` | `false` | Requires current `VERDICT: PASS` ticket review before `ready` / `run`. |
| | `ticket_max_rounds` | `2` | Max auto-revise rounds during ticket review (min `1`). |
| | `auto_revise_ticket` | `false` | Lets ticket review / `tick` auto-revise `draft` tickets on `REVISE`. |
| | `ticket_rules` | `""` | Optional repo-relative Markdown ruleset appended to ticket review prompt. |
| `[board]` | `port` | `8765` | Localhost port for `harness board` (`127.0.0.1`). |
| `[pr]` | `enabled` | `false` | Manage PR lifecycle (push, Draft PR, Ready, merge) via CLI. |
| | `command` | `"gh"` | PR provider CLI executable. |
| | `remote` | `"origin"` | Git remote pushed to and synced from. |
| | `draft` | `true` | Open PR as draft after checks pass; mark ready after review passes. |
| | `auto_merge` | `true` | Auto-merge when ungated (`false` pauses with `gate_reason = "manual"`). |
| | `merge_method` | `"squash"` | `squash` \| `rebase` \| `merge`. |
| | `delete_branch` | `true` | Delete remote branch on PR merge. |
| `[extensions]` | `<key>` | `{}` | Optional free-form string table for project-local extensions. |

### Runners, Tiers & Checks

Built-in default runners: `gemini`, `claude`, `codex`, and `cursor` (command `agent`). Override or define custom runners under `[runners.<name>]`.

| Section | Key | Default | Notes |
| --- | --- | --- | --- |
| `[runners.<name>]` | `kind` | `<name>` | `gemini` \| `claude` \| `codex` \| `cursor` \| `shell`. |
| | `command` | `<name>` | Executable name or path. |
| | `args` | `[]` | Extra CLI flags (`shell` expands `{model}`, `{readonly}`, `{prompt_file}`). |
| | `env_drop` | `[]` | Env var names stripped from the runner subprocess environment. |
| `[tiers.<name>]` | `runner` | *(required)* | Primary runner name (`build`, `review`, `fast`, optional `eval`). |
| | `model` | *(required)* | Primary model identifier. |
| | `strategy` | `"fallback"` | `fallback` (try primary first) or `alternate` (rotate by task ID across pool). |
| | `fallbacks` | `[]` | List of `{ runner = "...", model = "..." }` backup candidates. |
| `[[checks]]` | `name`, `command` | *(required)* | Check display name and shell command. |
| | `cwd` | `"."` | Repo-relative working directory. |
| | `timeout_s` | `300` | Timeout in seconds (kills full process tree). |
| | `gpu` | `false` | Skipped unless `[loop].gpu_checks_enabled = true`. |
| | `continue_on_fail` | `false` | Keep running subsequent checks even if an earlier check failed. |

**Multi-runner tier routing example:**

```toml
[tiers.build]
runner = "gemini"
model = "pro"
strategy = "alternate"
fallbacks = [{ runner = "claude", model = "sonnet" }]

[tiers.review]
runner = "claude"
model = "sonnet"
fallbacks = [{ runner = "gemini", model = "pro" }]
```

With `strategy = "alternate"`, consecutive task IDs rotate the primary candidate (`T-001` starts on candidate 0, `T-002` on candidate 1). Any high-signal quota/rate-limit error records a UTC cooldown in `.harness/cooldowns.json` (parsed reset time clamped to `[60s, 24h]`, default `30m`), logs `runner.fallback`, and fails over to the next active candidate. When `review.require_different = true`, the actual `(runner, model)` that built the task is dynamically excluded from `[tiers.review]`'s candidate pool.

### Evals, Ledger & Self-Improvement

| Section | Key | Default | Notes |
| --- | --- | --- | --- |
| `[eval]` | `enabled` | `false` | Enables inline Stage 6 eval execution. |
| | `require_eval_plan` | `false` | Requires `## Eval Plan` in tickets during template & ticket review. |
| | `soft_gate_on_regression` | `true` | Pauses in `needs-human` (`eval`) on `regressed`, `invalid-eval`, or `not-comparable`. |
| `[[evals]]` | `name`, `command` | *(required)* | Unique suite name and script command (reads `HARNESS_EVAL_OUT`). |
| | `cwd` | `"."` | Repo-relative working directory. |
| | `timeout_s` | `180` | Timeout in seconds (min `1`). |
| | `min_samples` | `1` | Minimum required `sample_size` in output JSON (min `1`). |
| | `gpu` | `false` | Skipped unless `loop.gpu_checks_enabled = true`. |
| | `inline` | `false` | Runs automatically at Stage 6 (at most one suite may be `true`). |
| `[evals.metrics.<k>]` | `direction` | *(required)* | `"higher"` or `"lower"` is better. |
| | `tolerance` | `0.0` | Finite `>= 0` noise band before flagging improvement/regression. |
| `[ledger]` | `enabled` | `false` | Appends post-merge task outcomes and eval deltas to `ledger.jsonl`. |
| | `path` | `""` | Custom ledger path (defaults to `<state_dir>/ledger.jsonl`). |
| | `reflect_on_review_rounds` | `2` | Flags merged tasks with `>= N` review rounds for `harness ledger reflect` (min `1`). |
| `[self_improve]` | `mode` | `"propose"` | `off` \| `propose` \| `draft` (never auto-queues `ready`). |
| | `max_depth` | `1` | Max self-improvement proposal chain depth (min `0`). |

---

## 4. On-Disk `.harness/` State Layout

All runtime state lives under `[project].state_dir` (default `.harness/`, gitignored):

```text
.harness/
  tasks/<id>.json                  # TaskState (status, branch, attempts, gate_reason, feedback, PR, eval)
  summaries/<id>.md                # Two-part PR / change summary (see docs/templates/pr.md)
  runs/<id>/                       # Per-step prompts, stdout/stderr, check logs, and inline eval JSON
    build-01.log                   #   builder prompt + output
    checks-01.log                  #   failed check outputs
    review-01.log                  #   code review prompt + output
    ticket-review-01.log           #   pre-build ticket review output
    ticket-revise-01.log           #   auto-revise output
    eval-<suite>-01.json           #   inline / task eval JSON payloads
  runs/standalone/                 # Standalone `harness eval` JSON outputs
  artifacts/<id>/                  # Visual evidence ($HARNESS_ARTIFACTS_DIR) and copied eval artifacts
  evals/<suite>.baseline.json      # Committed baseline SHA and metric values per eval suite
  locks/<id>.lock                  # Per-task PID lock (stale dead-PID locks recovered on `tick`)
  merge.lock                       # Exclusive PID lock serializing local rebase -> recheck -> FF merge
  cooldowns.json                   # Active UTC quota cooldown timestamps per `runner:model`
  events.jsonl                     # Append-only structured event stream (tail shown in Mission Control)
  ledger.jsonl                     # Append-only post-merge outcome, reflection, and proposal log
  paused                           # Presence file created by `harness pause` (removed by `resume`)
```
