# 03 — Operational Playbook, Open Gaps & Evidence-First Standard

← [02 — Hillclimb Case Study](02-hillclimb-case-study.md) | [Evidence Hub](README.md)

Actionable configuration guidance synthesized from all **357 empirical runs**, anti-patterns disproven by the data, open engineering gaps, and the four-gate standard required before any comparative claim enters [`README.md`](../../README.md).

---

## 1. Recommended `agent-harness` Configuration

1. **Default to a lower-effort frontier builder.** Spend tokens on a stronger base model at lower reasoning effort (e.g., `opus:low` or equivalent) rather than pairing a weaker builder with a heavy reviewer ([E-002](01-harness-benchmarks.md#e-002--effort-tier-sweep-on-non-ceiling-tasks-54-runs)).
2. **Shift critique *before* Stage 3 (`require_ticket_review = true`).** Pre-build cross-model ticket review was the highest-leverage quality gate across both studies — rejecting contradictory specs with `0` builder calls (`t03`) and catching spec/math/test defects on **`17/18` (`94%`)** real hillclimb tickets so **`17/18`** passed post-build code review on Round 1 ([Case Study §2](02-hillclimb-case-study.md#2-agent-harness-governance-telemetry-27-tickets-18-in-hillclimb-window)).
3. **Lean on isolation, deterministic checks, and `[protected]` gates for throughput and safety.** Use parallel `loop.concurrency`, isolated worktrees, locked rebase + post-rebase re-verification, `[protected].paths`, and inline Stage 6 continuous-metric `[[evals]]`.
4. **Use code review selectively and cross-family.** Reserve multi-round review for changes with architectural, math-constant, security, or contract risk — and pair distinct model families (`[review].require_different = true`) rather than same-family review on a strong builder.
5. **Route by task shape when multiple frontier families are configured.** Focused bugfixes/localization benefit from fast localization models (`opus` `2.0×–4.7×` faster on Click/SymPy); large multi-file feature builds benefit from fast bulk-generation models (`gemini-4-hydrogen` `1.3×–1.8×` faster on 20-file epics).
6. **Know when to stop an outer hillclimbing / RSI loop:**
   - Expect **~90% of structural gains in the first 2–3 measured cycles**.
   - Stop (or expand your probe surface / increase `n`) once single-step deltas drop below `n = 1` variance or a new proxy metric triggers Goodharting.
   - Always run a **multi-model held-out validation** before declaring an optimization general — gains tuned on one model family can reveal hidden prompt sensitivity on another.

---

## 2. Anti-Patterns Disproven by Data

| Anti-Pattern | What the Data Showed |
|---|---|
| **"Weak builder + strong reviewer beats a strong builder."** | Disproven in E-001 & E-002: `sonnet:high -> opus:high` trailed `opus:high` (`61.1%` vs. `77.8%` on Dev-6) and was strictly dominated by `opus:low` (`-16.7 pp`, 40% more expensive, `2.2×` slower). |
| **"Always-on same-family review raises unit-test pass rate on a frontier builder."** | Disproven in E-002: `opus:low -> opus:med` nearly doubled total spend (`$19.18` vs. `$10.06`), increased median wall time (`245.4s` vs. `155.6s`), and caused a reviewer-nudged contract-test regression. |
| **"Max reasoning effort is worth paying on every ticket."** | Disproven in E-002: `opus:low` matched `opus:high` on Dev-6 at 34% lower cost and 25% lower median wall time. |
| **"Keep running the hillclimb loop until every metric hits target."** | Disproven in the `asset-foundry` case study: after Loop 2's inflection point, Loop 3 Goodharted on `rgb_l1` (48 turns chasing a flawed reference arm) and Loop 4's deltas fell inside `n = 1` noise. |
| **"Optimizing against a small dev bench improves the whole repo."** | Disproven in the `asset-foundry` case study: `4` hillclimb waves touched `21/46` modules (`46%`) while leaving `25/46` (`54%` — review UI, catalog, assembly, specialized parts, texture baking) completely untouched. |

---

## 3. Open Gaps

The following gaps are tracked openly rather than papered over:

1. **Controlled closed-loop RSI ledger evaluation (`off` / `on` / `placebo`).** `ledger.jsonl` records merged outcomes and `harness ledger reflect` proposes follow-ups, but automated injection of learned rules into future builds still needs a controlled chain benchmark comparing `off`, `on`, and a length-matched `placebo` prompt.
2. **Higher-repeat (`n >= 3`) multi-model held-out benchmarks.** Our 18-run held-out validation proved cross-model generalization directionally across `Opus`, `Gemini Neon`, and `Gemini Hydrogen`, but `n = 1` per cell cannot support tight bootstrap confidence intervals (and static animation strip judging remains noisy at `ρ = 0.02`).
3. **Human-authored (non-self-rendered) animation references.** Animation benchmarks currently use reference motion strips rendered by the target rig itself; external reference sheets/videos are needed for unbiased absolute quality scoring.
4. **Externalized outer-loop stop rules.** Stopping at the diminishing-returns inflection point still relied on human transcript + ledger audit rather than an automated variance/saturation detector.

*(Previously tracked gaps — exposing exact `[[checks]]` commands in `_build_prompt`, Round-2+ incremental review diffs, and a first real continuous-metric Stage 6 eval (`recipes-probe`) — have landed on `main` and been verified in production.)*

---

## 4. Evidence-First Development Standard

Every non-trivial capability added to `agent-harness` must clear four gates before landing (and before any comparative claim enters [`README.md`](../../README.md)):

1. **Concrete problem first.** Tie the change to a real failure mode, operational bottleneck, or eval gap, and pass the Decision Ladder in [`AGENTS.md`](../../AGENTS.md) (does it need to exist; does git/stdlib/an existing module already solve it; can we delete or simplify instead?).
2. **Fast deterministic tests.** Add or update unit tests in `tests/` (pure-function tests plus temp git repos with the `shell` mock runner for loop/gate paths) so regressions fail in seconds via `python -m pytest -q`.
3. **Anti-bloat `self-probe` compliance.** Keep `harness eval --suite self-probe` green within the `harness.toml` tolerances (`total_py_loc`, `max_module_loc`, `config_knob_count`, and `external_deps = 0`).
4. **Paired empirical evidence (including nulls and negatives).** Any feature claiming accuracy, cost, latency, or self-improvement gains must be backed by a paired run logged under [`docs/evidence/`](README.md) — reporting null results, regressions, diminishing returns, and confidence intervals honestly — before summarizing that claim in [`README.md`](../../README.md).
