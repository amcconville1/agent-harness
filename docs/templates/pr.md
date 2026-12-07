# Standard PR / Change Summary Template

`agent-harness` writes a structured change summary to:

```text
.harness/summaries/<id>.md
```

- **Mission Control & manual PRs:** Rendered directly inside the Mission Control task drawer (`GET /api/task/<id>/diff`) and written in standard GitHub-Flavored Markdown so you can copy it into any PR description.
- **Automated PR lifecycle (`[pr].enabled = true`):** Passed directly as `--body-file` to `gh pr create` (when opening the Draft PR after checks pass) and `gh pr edit` (on review-fix updates and when marking the PR Ready for Review).
- **Lifecycle timing:** Written before the protected-path gate (so `needs-human` tasks already show a complete summary) and refreshed by `run_task()` when auto-merging onto `focus_branch` (either via local fast-forward or `gh pr merge`). Manual `harness task approve` merges the branch or PR and removes the worktree while keeping the pre-gate summary.

Like the [ticket template](ticket.md), it uses a **two-part layout**:
1. **Human-readable top** — `Summary`, `Verification`, and `Human review notes` so a reviewer can decide in seconds.
2. **Collapsible Agent Context** — `<details><summary>Agent Context</summary>` holding `Changed files`, `Checks run`, `Review history`, and `Metadata` (branch, models, attempts, spend, commit, revert command).

## Template

````markdown
# <id>: <title>

## Summary
- Short description of the task outcome (pulled from the ticket `## Summary`, or the task title).

## Verification
- Checks (<passed>/<total> passed): `<name>` PASS (<duration>s), ...
- Code review: PASS after <rounds> round(s) by `<runner>:<model>`.
- Eval (`<suite>`): <verdict> — <summary> *(included when an inline eval ran)*

## Human review notes
- Touches protected paths: `<paths>` (approve via Mission Control or `harness task approve <id>`), touches visual/feel paths: `<paths>`, eval `<suite>` `<verdict>` (`regressed` / `invalid-eval` / `not-comparable`), merged `<short-sha>` onto `<focus_branch>`, or no protected paths touched.

<details><summary>Agent Context</summary>

## Changed files
- `path/to/changed_file.py`
- `tests/test_changed_file.py`

## Checks run
- `ruff-lint`: PASS (0.5s)
- `pytest`: PASS (3.2s)

## Review history
- Round 1: PASS (or FIX — <findings>)

## Metadata
- Task: `<id>`
- Status: `<status>`
- Branch: `task/<id>` -> `<focus_branch>`
- Landed commit: `<sha or pending>`
- PR: `<pr-url>` (#<number>) *(included when `[pr].enabled = true` and a PR exists)*
- Builder: `<runner>:<model>`
- Reviewer: `<runner>:<model>`
- Attempts: `<n>` | Review rounds: `<r>` | Cost: `$<usd>`
- Revert: `harness revert <id>` / `git revert <short-sha>`

</details>
````

### How Mission Control renders it

- `GET /api/task/<id>/diff` includes `"summary"` read from `.harness/summaries/<id>.md` (or `""` when not yet generated).
- The task drawer in `harness board` renders the human-readable top section visibly and converts the `<details><summary>Agent Context</summary>...</details>` block into a safe, HTML-escaped collapsible `<details>` element.

---

## Filled example

````markdown
# T-014: Add exponential backoff with jitter to webhook retries

## Summary
- Replace fixed 5-second webhook retry sleeps with capped exponential backoff and full jitter so transient downstream outages do not cause thundering-herd retries.

## Verification
- Checks (2/2 passed): `ruff-lint` PASS (0.5s), `pytest` PASS (3.4s)
- Code review: PASS after 2 round(s) by `claude:sonnet`.

## Human review notes
- Merged `c91a4e2f` onto `main`. Revert with `harness revert T-014` or `git revert c91a4e2f`.

<details><summary>Agent Context</summary>

## Changed files
- `src/webhooks/dispatcher.py`
- `tests/test_webhooks.py`

## Checks run
- `ruff-lint`: PASS (0.5s)
- `pytest`: PASS (3.4s)

## Review history
- Round 1: FIX — [bug] src/webhooks/dispatcher.py:88 jitter can exceed max_delay_s; [missing-test] tests/test_webhooks.py add ceiling clamp test
- Round 2: PASS

## Metadata
- Task: `T-014`
- Status: `done`
- Branch: `task/T-014` -> `main`
- Landed commit: `c91a4e2f`
- Builder: `gemini:gemini-2.5-pro`
- Reviewer: `claude:sonnet`
- Attempts: `2` | Review rounds: `2` | Cost: `$0.1420`
- Revert: `harness revert T-014` / `git revert c91a4e2f`

</details>
````
