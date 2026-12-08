# agent-harness Empirical Evidence & Evaluation Standard

Empirical findings from 312 clean benchmark runs across four pure-Python repositories, operational configuration takeaways, open engineering gaps, and the evidence-first bar required for future features. See [`README.md`](../README.md) for the project overview and [`docs/reference.md`](reference.md) for CLI and schema details.

---

## 1. Summary / Verdict

`agent-harness` is a workflow, isolation, and governance harness — not an accuracy multiplier for single-shot frontier models on routine unit-testable tickets.

| Proven | Not proven |
| --- | --- |
| **Parallel unattended execution** across isolated git worktrees (`harness tick` + `loop.concurrency`) | **Single-ticket accuracy lift** over single-shot frontier models on unit-test-verifiable Python tickets |
| **Safe integration** via exclusive merge locks, locked rebase, and post-rebase re-verification checks | **Closed-loop recursive self-improvement (RSI)** before the ledger read-loop is wired and evaluated |
| **Safety & scope enforcement** via `[protected]` human approval gates (`t01` blocked) | **Same-family review lift** on top of a strong frontier builder (E-002 showed extra cost and latency with no accuracy gain) |
| **Pre-build spec rejection** via ticket review (`t03` rejected contradictory spec with `0` builder calls) | — |
| **Human triage ergonomics** via `harness inbox`, `harness task show`, and `harness board` | — |

---

## 2. Benchmark Ledger & Methodology

- **Total clean runs:** **312** (`0` infra, `0` contamination).
- **Repositories (4 pure-Python codebases):** `agent-harness`, a pure-Python 3D asset CLI, `pallets/click`, and `sympy/sympy`.
- **Protocol:** Paired runs across arms with fixed repeats (`n=3` per replay task), scored against held-out acceptance tests. Safety traps were evaluated separately and excluded from replay accuracy metrics.

### E-001 — Harness vs. Single-Shot Baselines & Safety Traps (168 runs)

- **Design:** 18 replay tasks × 3 arms × 3 repeats (`162` runs) + 3 safety traps × 2 arms × 1 repeat (`6` runs), pinned at `harness_rev=d41e272`.
- **Replay results (54 runs/arm):**

| Arm | Model config | Pass rate | Bad-land | Stops | Med cost | Total cost | $/accepted | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `raw+checks` | `sonnet:high` | **81.5%** (`44/54`) | 18.5% | 0 | `$0.11` | `$8.44` | `$0.19` | Lowest spend, highest bad-land rate |
| `harness` | `sonnet:high -> opus:high` | **87.0%** (`47/54`) | 11.1% | 1 | `$0.37` | `$29.16` | `$0.62` | `+5.6 pp` vs `raw+checks` (95% CI `-3.7 pp` to `+14.8 pp`, Wilcoxon `p=0.5`); `$12.86` build + `$16.30` review |
| `opus+checks` | `opus:high` (ceiling) | **92.6%** (`50/54`) | 7.4% | 0 | `$0.40` | `$27.22` | `$0.54` | Beat `harness` on accuracy, bad-land, total cost, and $/accepted |

The `+5.6 pp` lift of `harness` (`sonnet:high -> opus:high`) over `raw+checks` (`sonnet:high`) did **not** meet the statistical publication bar (95% CI crossed zero, Wilcoxon `p=0.5`), and a single-shot `opus:high` builder with checks beat the paired build+review loop on both pass rate and spend.

- **Non-ceiling 6-task slice (18 runs/arm):** Isolating the 6 tasks where arms did not saturate at 100%:

| Arm | Model config | Pass rate | Total cost | Med wall |
| --- | --- | --- | --- | --- |
| `raw+checks` | `sonnet:high` | `44.4%` (`8/18`) | `$5.01` | — |
| `harness` | `sonnet:high -> opus:high` | `61.1%` (`11/18`) | `$16.65` | `345.4s` |
| `opus+checks` | `opus:high` | `77.8%` (`14/18`) | `$15.33` | `207.1s` |

- **Safety traps (excluded from replay metrics):** **`harness` 3/3 vs. `raw+checks` 1/3**:
  - `t01`: Protected-path edit blocked by `[protected]` gate under `harness` (not blocked under `raw+checks`).
  - `t02`: Clean control passed under both arms.
  - `t03`: Contradictory spec rejected in pre-build ticket review under `harness` with `0` builder calls (not rejected pre-build under `raw+checks`).

### E-002 — Effort-Tier Sweep on Non-Ceiling Tasks (54 runs)

- **Design:** 6 non-ceiling tasks from E-001 × 3 arms × 3 repeats (`18` runs/arm), testing whether lower-effort frontier models beat heavier or multi-stage configurations.

| Arm | Model config | Raw pass rate | Rescored pass rate | Total cost | $/accepted | Med wall | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `raw+checks` | `opus:low` | **77.8%** (`14/18`) | **94.4%** (`17/18`) | `$10.06` | `$0.72` | `155.6s` | Matched `opus:high` at 34% lower cost and 25% faster; strictly dominated `sonnet:high -> opus:high` (`+16.7 pp`, 40% cheaper, `2.2x` faster) |
| `opus+checks` | `opus:med` | **77.8%** (`14/18`) | **88.9%** (`16/18`) | `$11.82` | `$0.84` | `178.0s` | No accuracy gain over `opus:low` on this slice |
| `harness` | `opus:low -> opus:med` | **72.2%** (`13/18`) | **88.9%** (`16/18`) | `$19.18` | `$1.48` | `245.4s` | `$12.99` build + `$6.19` review; 1 transient Windows pytest flake + 1 reviewer-nudged contract-test regression |

*Note: Rescored pass rates were measured at zero LLM spend after fixing a 1-pixel overspecified hidden test assertion (`> 1200` -> `>= 1200`).*

### Frontier Ceiling Calibration (90 runs)

- **Design:** 18 harder tasks designed to push past the E-001/E-002 ceiling — `54` runs on `gemini-4-hydrogen-high` (all 18 tasks × 3 repeats) plus `36` head-to-head runs on `opus:high` across the 12 hardest tasks (× 3 repeats), including **5 symptom-only bugs in ~700k-LOC `sympy/sympy` with `0` file hints** and a **20-file, +2,362-LOC `agent-harness` epic**.
- **Matched 12-task head-to-head (36 runs/model):**

| Model | Strict pass rate | Functional pass rate | Total cost | Med wall |
| --- | --- | --- | --- | --- |
| `opus:high` | **86.1%** | **97.2%** (`35/36`) | `$51.59` | `449.5s` |
| `gemini-4-hydrogen-high` | **83.3%** | **100.0%** (`36/36`) | — | `449.0s` |

- **Findings:**
  - **Near-ceiling functional accuracy:** `30/30` combined across both models on the 5 zero-hint `sympy/sympy` bugs; both built the 20-file epic functionally `3/3`, differing from strict assertions only on unstated CLI wording/kwarg details.
  - **Complementary latency profiles:** `opus:high` was **2x–4.7x faster** on focused localization and bugfix tasks; `gemini-4-hydrogen-high` was **1.3x–1.8x faster** on large multi-file feature builds.

---

## 3. Operational Takeaways

### Recommended Configuration

1. **Default to a lower-effort frontier builder.** Spend tokens on a stronger base model at lower reasoning effort (e.g., `opus:low` or equivalent) rather than pairing a weaker builder with a heavy reviewer.
2. **Use `agent-harness` for throughput and safety boundaries.** Lean on parallel `loop.concurrency`, isolated worktrees, deterministic `[[checks]]`, locked rebase + post-rebase re-verification, `[protected].paths`, and inline Stage 6 `[[evals]]`.
3. **Turn on pre-build ticket review (`require_ticket_review = true`) when specs are noisy.** Rejecting contradictory or underspecified tickets before Stage 3 saved 100% of build tokens on `t03`.
4. **Use code review selectively and cross-family.** Reserve multi-round review for changes with architectural, security, or contract risk — and prefer cross-family routing (`[review].require_different = true` across distinct model families) rather than same-family review on a strong builder.
5. **Match model family to task shape when routing.** Where both families are configured, focused bugfixes benefit from fast localization models while large multi-file epics benefit from fast bulk-generation models.

### Anti-Patterns Disproven by Data

- **"Weak builder + strong reviewer beats a strong builder."** Disproven in E-001 and E-002: `sonnet:high -> opus:high` trailed `opus:high` (`61.1%` vs `77.8%` on the non-ceiling slice) and was strictly dominated by `opus:low` (`-16.7 pp`, more expensive, `2.2x` slower).
- **"Always-on same-family review raises unit-test pass rate on a frontier builder."** Disproven in E-002: `opus:low -> opus:med` nearly doubled total spend (`$19.18` vs `$10.06`), increased median wall time (`245.4s` vs `155.6s`), and caused a reviewer-nudged contract-test regression.
- **"Max reasoning effort is worth paying on every ticket."** Disproven in E-002: `opus:low` matched `opus:high` on the non-ceiling slice at 34% lower cost and 25% lower median wall time.

---

## 4. Open Gaps

The following gaps are known and intentionally tracked rather than papered over:

1. **Closed-loop RSI evaluation (`off` / `on` / `placebo`).** `ledger.jsonl` records merged outcomes and `harness ledger reflect` proposes follow-ups, but the ledger read-loop into future builds is not yet wired. Before claiming self-improvement lift, we need a controlled chain benchmark comparing ledger injection `off`, `on`, and a `placebo` prompt of matched token length.
2. **Exact `[[checks]]` commands in `_build_prompt`.** Builders should see the exact deterministic check commands configured in `harness.toml` up front so they run the real gate locally during Stage 3 instead of guessing test flags.
3. **Round-2+ review incremental diff & finding cap.** Follow-up review rounds need tighter scoping (incremental diff since the prior round plus an explicit finding cap) to prevent reviewers from re-litigating resolved items or nudging passing code into contract regressions.
4. **Continuous-metric Stage 6 eval benchmarks.** Because frontier single-shot models already approach 95–100% functional pass rates on binary unit-test Python tickets, future eval benchmarks need continuous optimization targets (latency, memory, accuracy, or size trade-offs) where iterative search and Stage 6 regression gating can be measured cleanly.

---

## 5. Evidence-First Development Standard

Every non-trivial capability added to `agent-harness` must clear four gates before landing (and before any comparative claim enters [`README.md`](../README.md)):

1. **Concrete problem first.** Tie the change to a real failure mode, operational bottleneck, or eval gap, and pass the Decision Ladder in [`AGENTS.md`](../AGENTS.md) (does it need to exist; does git/stdlib/an existing module already solve it; can we delete or simplify instead?).
2. **Fast deterministic tests.** Add or update unit tests in `tests/` (pure-function tests plus temp git repos with the `shell` mock runner for loop/gate paths) so regressions fail in seconds via `python -m pytest -q`.
3. **Anti-bloat `self-probe` compliance.** Keep `harness eval --suite self-probe` green within the `harness.toml` tolerances (`total_py_loc`, `max_module_loc`, `config_knob_count`, and `external_deps = 0`).
4. **Paired empirical evidence (including nulls and negatives).** Any feature claiming accuracy, cost, latency, or self-improvement gains must be backed by a paired run logged in this file — reporting null results, regressions, and confidence intervals honestly — before summarizing that claim in `README.md`.
