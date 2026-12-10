# agent-harness Empirical Evidence Hub

Clear, audit-backed results from **357 empirical runs** evaluating `agent-harness` across controlled multi-repo benchmarks and a real-world iterative self-improvement (hillclimbing / RSI) production run.

> [!IMPORTANT]
> **The 15-Second Verdict**
> `agent-harness` is a **workflow, isolation, spec-gating, and governance harness** — **not** an accuracy multiplier for single-shot frontier models on routine unit-test Python tickets.
>
> - **Where it wins decisively:** parallel unattended execution in isolated worktrees, safety boundaries (`3/3` traps caught vs. `1/3` raw; `2/2` protected-path pauses in production), pre-build spec rejection (**`17/18` tickets caught before builder spend → `17/18` Round-1 code-review passes**), and **eval-driven iterative optimization** (cutting a 3D asset CLI's 2× token tax in half and driving `100%` mesh/rig reliability across 3 frontier models).
> - **Where it does *not* win:** wrapping an already-strong frontier model in always-on same-family code review on unit-testable tickets (`opus:low` raw beat `opus:low -> opus:med` on accuracy, cost, and speed), or running unbounded hillclimb loops past the noise floor (**~90% of gains landed in 2 loops**; Loops 3–4 hit diminishing returns).

---

## Clear Results at a Glance

| Claim / Capability | Verdict | Headline Evidence | Source |
|---|---|---|---|
| **Safety & scope boundaries** (`[protected]` gates, pre-build spec rejection) | **PROVEN** | **`3/3` vs. `1/3`** on controlled safety traps (`t01`, `t03`); **`2/2`** protected-path pauses in production (`T-014`, `T-025`) | [Benchmarks](01-harness-benchmarks.md#safety-traps-6-runs) · [Case Study](02-hillclimb-case-study.md#2-agent-harness-governance-telemetry-27-tickets-18-in-hillclimb-window) |
| **Pre-build ticket review** (`ticket_review` catching spec/math/test flaws before build) | **PROVEN** | Caught real defects on **`17/18` (`94%`)** hillclimb tickets (`42` failed rounds) before spending builder tokens → **`17/18` (`94%`) passed code review on Round 1** | [Case Study](02-hillclimb-case-study.md#2-agent-harness-governance-telemetry-27-tickets-18-in-hillclimb-window) |
| **Reliable unattended integration** (worktrees, locked rebase, post-rebase rechecks, Stage 6 evals) | **PROVEN** | **`27/27`** production tickets merged cleanly (`32/32` green check runs, `4` post-rebase rechecks, `100%` Stage 6 inline eval pass; last **`16` straight tickets: `0` build/infra fails**) | [Case Study](02-hillclimb-case-study.md#2-agent-harness-governance-telemetry-27-tickets-18-in-hillclimb-window) |
| **Eval-driven hillclimbing / RSI loop** (continuous-metric improvement governed by `agent-harness`) | **PROVEN (WITH CEILING)** | Cut Opus 4-prop set cost **`1.35× → 0.48×`** (`$0.86` vs. `$1.80`) & tokens **`2.18× → 0.51×`**, drove **`100%` (`12/12`)** mesh limits vs. `58%` (`7/12`) raw, and won unseen animations across all 3 models (**`0.47×–0.70×`** wall time, **`+0.00` to `+1.25`** x-fam quality). **Ceiling:** peaked at **Loop 2**; only **`46%`** of repo modules (those probed) changed. | [Case Study](02-hillclimb-case-study.md#3-the-diminishing-returns-curve-loops-04) |
| **Model routing by task shape** (`opus:high` vs. `gemini-4-hydrogen-high`) | **PROVEN** | Near-ceiling functional parity (`97.2%` vs. `100.0%` over 72 runs), with complementary speed: `opus` **2.0×–4.7× faster** on focused bugfixes; `hydrogen` **1.3×–1.8× faster** on large multi-file builds | [Benchmarks](01-harness-benchmarks.md#frontier-calibration-90-runs--72-run-head-to-head) |
| **Single-ticket accuracy lift from same-family review** (unit-test Python bugs) | **DISPROVEN** | `opus:low` raw (**`94.4%`** rescored / `77.8%` raw, `$10.06`, `155.6s`) strictly dominated both `sonnet:high -> opus:high` (`61.1%`, `$16.65`, `345.4s`) and `opus:low -> opus:med` (`88.9%` rescored / `72.2%` raw, `$19.18`, `245.4s`) | [Benchmarks](01-harness-benchmarks.md#e-002--effort-tier-sweep-on-non-ceiling-tasks-54-runs) |
| **Autonomous closed-loop ledger injection** (`off` / `on` / `placebo`) | **NOT YET PROVEN** | `ledger.jsonl` and `harness ledger reflect` run today, but automated prompt injection into future builds still requires a controlled `off`/`on`/`placebo` chain eval | [Playbook & Gaps](03-playbook-and-standard.md#3-open-gaps) |

---

## Reading Guide

| Document | What You Will Find | Runs / Artifacts |
|---|---|---|
| [**01 — Controlled Harness Benchmarks**](01-harness-benchmarks.md) | Clear verdicts, Pareto frontier chart, E-001/E-002 cost-vs-accuracy tables, safety traps (`t01`–`t03`), and the 72-run `opus:high` vs. `gemini-4-hydrogen-high` calibration | **312** clean runs across 4 pure-Python repos (`0` infra, `0` contamination) |
| [**02 — Hillclimb / RSI Case Study (`asset-foundry`)**](02-hillclimb-case-study.md) | Real production case study showing when benefits peak (**Loop 2**), when diminishing returns & Goodhart traps hit (**Loops 3–4**), repo scope (`46%` touched vs. `54%` untouched), `agent-harness` ticket-review telemetry, and **3-model held-out validation** (`Opus`, `Gemini Neon`, `Gemini Hydrogen`) | **27** merged tickets (`18` in hillclimb window) + **4** dev loops + **18** held-out validation runs |
| [**03 — Operational Playbook & Evidence Standard**](03-playbook-and-standard.md) | Recommended `harness.toml` settings backed by data, disproven anti-patterns (including when to stop an RSI loop), open engineering gaps, and the 4-gate Evidence-First Standard for future features | Actionable rules + 4-gate merge bar |

---

## Visual Summary Charts

All charts in [`charts/`](charts/) are zero-dependency GitHub-native SVGs matching [`docs/lifecycle.svg`](../lifecycle.svg):

- [`charts/pareto-dev6.svg`](charts/pareto-dev6.svg) — Dev-6 Accuracy vs. Total Cost Pareto Frontier (E-001 & E-002)
- [`charts/benchmark-312-summary.svg`](charts/benchmark-312-summary.svg) — E-001 Replay, Safety Traps (`3/3` vs. `1/3`), and 72-Run Frontier Head-to-Head
- [`charts/hillclimb-curve.svg`](charts/hillclimb-curve.svg) — Diminishing-Returns Curve (Loops 0–4), Harness Governance Funnel, and Repo Scope (`46%` vs. `54%`)
- [`charts/heldout-3model.svg`](charts/heldout-3model.svg) — 3-Model Held-Out Generalization (`Opus`, `Gemini Neon`, `Gemini Hydrogen`) on 4-Prop Sets & Unseen Animations

---

*See [`README.md`](../../README.md) for the project overview and [`docs/reference.md`](../reference.md) for CLI flags and `harness.toml` schema.*
