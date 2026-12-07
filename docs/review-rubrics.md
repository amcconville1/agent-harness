# Review Rubrics

`agent-harness` runs two distinct read-only reviews at opposite ends of a task:
1. **Ticket Reviewer** — catches weak specs, duplicate systems, and broken test plans *before* spending builder tokens.
2. **Code Reviewer** — catches real defects in the git diff *after* deterministic checks pass, using a different `(runner, model)` than the builder.

## At a glance

| Dimension | Ticket Reviewer (Stage 2) | Code Reviewer (Stage 5) |
| --- | --- | --- |
| **When it runs** | Pre-build (`harness task review`, `ready`, `run`, or `tick` auto-revise) | Post-build, after all enabled `[[checks]]` pass |
| **Input** | Task file (`tasks/T-*.md`), repo files, `review.ticket_rules`, protected globs | Task spec, git diff against `focus_branch`, passing check summary |
| **Access** | Read-only in repo root | Read-only in task worktree |
| **Pass verdict** | `VERDICT: PASS` | `VERDICT: PASS` |
| **Reject verdict** | `VERDICT: REVISE` + `[category] description` | `VERDICT: FIX` + `[category] file:line description` |
| **Loop cap** | `review.ticket_max_rounds` (default `2`, when auto-revise enabled) | `review.max_rounds` (default `3`) |
| **On cap reached** | Stops and records concrete `ticket_findings` for human | Pauses in `needs-human` (never auto-merges unreviewed fixes) |
| **Cross-model rule** | Uses `[tiers.review]` (fallback `[tiers.fast]`) | Dynamically excludes the task's actual builder `(runner, model)` across `[tiers.review]`'s candidate pool when `review.require_different = true` |

---

## 1. What makes a good ticket

A good ticket gives a builder everything needed to ship a minimal, verifiable change in one pass:

- **One concrete problem** with a clear `## Source` (user note, issue, or failing check).
- **Falsifiable `## Done when` checklist** where each item maps to a test or deterministic check.
- **Tight `## Out of scope`** that explicitly rules out drive-by refactors and unrelated files.
- **Accurate `## Files to read` and `## Test plan`** pointing to real paths and commands in the repo.
- **Minimal-change bias** — extends the existing owning module instead of introducing a parallel system.

See [docs/templates/ticket.md](templates/ticket.md) for the full template and filled example.

---

## 2. What the Ticket Reviewer looks at

Ticket review runs in two stages:

### Stage A — Deterministic template check (zero tokens)
`validate_task_template()` rejects a ticket immediately if:
- The title is blank or still equal to the task ID.
- Any required section (`## Source`, `## Done when`, `## Out of scope`, `## Files to read`) is missing or empty.
- Untouched template placeholder text remains in the body.
- `## Done when` has no checklist bullet item.
- `eval` frontmatter names an unknown `[[evals]]` suite, or `[eval].require_eval_plan = true` and `## Eval Plan` is missing, empty, or still contains placeholders.

### Stage B — Read-only codebase review
The reviewer inspects the actual repository (starting with `Files to read` and related modules) plus any optional project ruleset configured in `review.ticket_rules`, and evaluates five areas (six when `[eval].require_eval_plan = true`):

1. **Already exists / minimal change** — Does this capability already exist in the repo? Is the ticket proposing a brand-new system when extending or altering an existing module solves it?
2. **Definition of done & scope** — Are `Done when` items concrete, observable, and falsifiable? Is `Out of scope` tightly bounded?
3. **Test plan** — Are the planned tests and checks real, accurate to this repo's tools/tests, and actionable?
4. **Robustness & second-order effects** — What breaks, degrades, leaks, or creates hidden coupling after this lands?
5. **Safety & rules** — Does the ticket respect `[protected].paths`, existing project decisions, and the project ruleset?
6. **Eval plan** *(when `[eval].require_eval_plan = true`)* — Is the `## Eval Plan` hypothesis falsifiable and matched to a real eval suite or rationale?

Only real specification flaws block — minor wording preferences do not.

### Ticket Reviewer output & categories

Output must contain either `VERDICT: PASS` on its own line, or `VERDICT: REVISE` followed by concrete `[category] description` blockers using these categories:

| Category | Meaning |
| --- | --- |
| `already-exists` | Capability already exists or should extend an existing module instead of adding a new one. |
| `scope` | Ticket is too broad, bundles unrelated work, or leaves `Out of scope` unbounded. |
| `done-when` | Acceptance criteria are vague, unfalsifiable, or missing key observable outcomes. |
| `testing` | Test plan references nonexistent tools/tests or fails to verify the core behavior. |
| `robustness` | Spec ignores failure modes, leaks, edge cases, or hidden coupling. |
| `safety` | Violates protected-path rules, project invariants, or configured `ticket_rules`. |
| `eval` | Missing/placeholder `## Eval Plan`, unfalsifiable hypothesis, or invalid `[[evals]]` suite reference. |
| `template` | Missing required section, blank title, or untouched template placeholder. |
| `other` | Concrete specification defect outside the categories above. |

### Auto-revise loop & digest invalidation

- Run manually with `harness task review <id> --revise`, or automate via `review.require_ticket_review = true` + `review.auto_revise_ticket = true` (which lets `harness tick` advance `draft` tickets through review/revise into `ready`).
- Each `REVISE` round invokes a scoped ticket-reviser agent (`[tiers.fast]` or `[tiers.build]`) allowed to edit **only** the task file, then re-runs `review_ticket` up to `review.ticket_max_rounds` (default `2`).
- Editing a ticket changes its SHA-256 spec digest and automatically invalidates any prior `PASS`.

---

## 3. What the Code Reviewer looks at

Code review runs read-only on `[tiers.review]` after automated checks pass. With `review.require_different = true` (default), the harness dynamically excludes the actual `(runner, model)` that built the task from `[tiers.review]`'s candidate pool (so alternating/fallback pools always cross-review).

The reviewer receives the task specification, the passing automated check summary, and **only** the task's git diff against `focus_branch`. It ignores unrelated code and blocks only on real defects:

| Category | What the reviewer checks |
| --- | --- |
| `bug` | Logic errors, broken edge cases, race conditions, wrong return values, or regressions. |
| `missing-test` | Behavior changes lacking unit, integration, or regression tests / meaningful assertions. |
| `criteria` | Unmet `## Done when` items, missing requirements, or drift from the task spec. |
| `bloat` | Unnecessary abstractions, dead/unused code, duplicated logic, or YAGNI over-engineering. |
| `safety` | Crash/panic/unwrap hazards, resource leaks, unsafe patterns, injection/XSS, or lifetime bugs. |
| `style` | Real readability, naming, or lint issues that hurt maintainability (never bikeshedding). |
| `other` | Concrete defects that do not fit the categories above. |

### Code Reviewer output

Output must contain either `VERDICT: PASS` on its own line, or `VERDICT: FIX` followed by concrete `[category] file:line description` blockers. Categorized findings are logged to `.harness/events.jsonl` and recorded in `.harness/summaries/<id>.md`.

### Blocker-only re-review & round cap

- **Round 2+ (blocker-only):** Follow-up rounds receive the exact prior blockers and explicitly instruct the reviewer to verify **only** whether those blockers are resolved and that the fix introduced no new bugs — no new unrelated nitpicks.
- **No unreviewed auto-merges:** Reviews cap at `review.max_rounds` (default `3`). If the final round still returns `VERDICT: FIX`, the task pauses in `needs-human` for human inspection instead of merging unreviewed changes.
