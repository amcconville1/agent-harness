# Standard Ticket Template

Every task in `tasks/T-<NNN>.md` uses a **two-part layout**:
1. **Human-readable top** — always visible in editors, GitHub, and Mission Control (`Summary`, `Source`, `Done when`, `Out of scope`).
2. **Collapsible Agent Context** — tucked inside `<details><summary>Agent Context</summary>` so humans skim the outcome fast while builders and reviewers still get exact files, tests, and evidence hooks.

`harness task new "<title>"` scaffolds this template automatically.

## Template

````markdown
+++
id = "T-001"
title = "Short imperative title"
brief = "B-001"
depends_on = []
checks = []
+++

## Summary
- One-sentence summary of the outcome for a human reader.

## Source
- Why this task exists (user note, issue link, or failing check).

## Done when
- [ ] Observable outcome verified by a test or deterministic check.

## Out of scope
- Keep edits strictly scoped to this task; do not refactor unrelated files.

<details><summary>Agent Context</summary>

## Files to read
- List key starting files or docs here.

## Test plan
- List targeted tests or commands that prove the change works.

## Evidence
- Optional: drop visual proof (.webp/.png/.mp4) into `$HARNESS_ARTIFACTS_DIR` via a task check.

## Eval Plan
- Hypothesis: Expected measurable outcome (quality, cost, latency, turns, or zero-regression).
- Measure: Configured eval suite (or `none` with rationale) and pass/regression criteria.

</details>
````

### Frontmatter fields

| Field | Required | Purpose |
| --- | --- | --- |
| `id` | Yes | Unique task ID (`T-001`, `T-002`, …); defaults to filename stem. |
| `title` | Yes | Short imperative description (must be non-blank and not equal to `id`). |
| `brief` | No | Optional parent milestone/brief grouping (e.g. `B-001`). |
| `human_gate` | No | Optional forced Stage 6 human gate: `"visual"`, `"manual"`, or `true` (maps to `"visual"`). Settable via `--human-gate`. |
| `eval` | No | Optional `[[evals]]` suite name or `"none"` (validated against configured suites during template check). Settable via `--eval`. |
| `depends_on` | No | Task IDs that must reach `done` before `harness tick` picks this task up. |
| `checks` | No | Extra shell commands run in addition to `[[checks]]` in `harness.toml`. |

### Template validation & review digest

- **Fast deterministic check (`validate_task_template`)** runs before any LLM token is spent: it requires a non-blank title, non-empty `## Source`, `## Done when`, `## Out of scope`, and `## Files to read` sections, zero untouched template placeholders, and at least one checklist item under `## Done when`. It also validates any non-`"none"` `eval` frontmatter value against configured `[[evals]]` suites, and when `[eval].require_eval_plan = true`, requires a non-empty `## Eval Plan` section with zero untouched Eval Plan placeholders.
- **Automatic invalidation:** `harness` hashes the frontmatter (including `human_gate` and `eval`) and body (`SHA-256`). Editing the ticket invalidates any previous `VERDICT: PASS` ticket review until re-reviewed.

---

## What makes a good ticket

- **Single, narrow goal:** One clear behavior change or bug fix — split multi-part features into dependent tickets (`depends_on`).
- **Extends before inventing:** Points to the existing module that owns the behavior rather than proposing a parallel helper or new abstraction.
- **Falsifiable `Done when`:** Every bullet can be proven true or false by a test, command, or observable output (avoid vague goals like "make it cleaner").
- **Explicit `Out of scope`:** Names adjacent refactors, UI tweaks, or follow-ups the builder must leave untouched.
- **Real `Files to read` & `Test plan`:** Lists files and test commands that actually exist in the repo.
- **Protected-path aware:** Calls out if a protected glob in `[protected].paths` must be touched, or keeps the change away from protected files.

See [docs/review-rubrics.md](../review-rubrics.md) for the exact criteria the Ticket Reviewer evaluates.

---

## Filled example

````markdown
+++
id = "T-014"
title = "Add exponential backoff with jitter to webhook retries"
brief = "B-003"
depends_on = []
checks = []
+++

## Summary
- Replace fixed 5-second webhook retry sleeps with capped exponential backoff and full jitter so transient downstream outages do not cause thundering-herd retries.

## Source
- Issue #142: partner endpoint outage caused 400 simultaneous webhook retries every 5s.

## Done when
- [ ] `next_retry_delay(attempt, base_s, max_s)` computes capped exponential backoff with full jitter in `[0, min(max_s, base_s * 2**attempt)]`.
- [ ] `WebhookDispatcher.send_with_retry` uses `next_retry_delay` and honors `max_attempts` from config.
- [ ] Unit tests cover attempt 0, growth, `max_s` ceiling clamping, and deterministic RNG seeding.
- [ ] All configured checks (`pytest`) pass cleanly.

## Out of scope
- Do not change the webhook payload schema, dead-letter storage, or HTTP client library.
- Do not modify `.github/workflows/` or deployment manifests.

<details><summary>Agent Context</summary>

## Files to read
- `src/webhooks/dispatcher.py` — current fixed-sleep retry loop.
- `src/webhooks/config.py` — existing retry settings (`base_delay_s`, `max_delay_s`, `max_attempts`).
- `tests/test_webhooks.py` — existing dispatcher test fixtures.

## Test plan
- Add unit tests in `tests/test_webhooks.py` for `next_retry_delay` bounds (including jitter never exceeding `max_delay_s`) and retry scheduling with an injected RNG/clock.
- Run `python -m pytest -q tests/test_webhooks.py` and full `python -m pytest -q`.

## Evidence
- No visual artifacts needed; test output is sufficient.

</details>
````
