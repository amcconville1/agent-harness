# 02 — Case Study: Eval-Driven Hillclimbing / RSI Loop on `asset-foundry`

← [01 — Controlled Benchmarks](01-harness-benchmarks.md) | [Evidence Hub](README.md) | Next: [03 — Playbook & Standard](03-playbook-and-standard.md)

The [312-run benchmark study](01-harness-benchmarks.md) showed that binary unit-test Python tickets saturate frontier models near 95–100%. This case study tests `agent-harness` on its real target workload: **multi-week, continuous-metric iterative optimization (hillclimbing / RSI)** of a real production repository ([`asset-foundry`](https://github.com/amcconville1/asset-foundry), a recipe-based 3D asset CLI that builds parametric geometry in plain Python and runs headless Blender for modifiers, studio rendering, rigging, and animation baking).

> [!IMPORTANT]
> **The 3 Key Questions Answered**
> 1. **Did the hillclimbing self-improvement loop work?** **Yes.** Pre-hillclimb diagnostic runs showed `asset-foundry` burning **1.86×–2.18× tokens** and **1.32×–1.49× USD cost** compared to raw Blender Python while losing on prop quality (`-0.76` revise, `-0.29` set). After the hillclimb, **Opus** flipped on the exact same 4-prop set from **`1.35× → 0.48×` cost (`$0.86` vs. `$1.80`)** and **`2.18× → 0.51×` tokens**, **`foundry` passed `12/12` (`100%`) mesh limits vs. `7/12` (`58%`) raw** across all 3 models, and **all 3 frontier models won unseen rigged animations** (`0.47×–0.70×` wall time, `0.46×–0.57×` output tokens, `0` median tool errors vs. `2–4` raw, `+0.00` to `+1.25` cross-family quality).
> 2. **How many loops before diminishing returns?** **2 measured optimization loops** (`exp-001` efficiency breakthrough + `exp-002` inflection point) delivered **~90% of the measurable lift**. Loops 3 and 4 (`exp-003` Goodhart regression + `exp-004` recovery) dropped below single-run (`n = 1`) noise.
> 3. **Entire repo or just the targeted featureset?** **Just the targeted featureset — `21` of `46` Python modules (`46%` of `foundry/`).** The remaining `25/46` (`54%`) were untouched because the 3 dev probes never exercised them.

---

## 1. Architecture: Inner Governance + Outer Domain Hillclimb

This study paired two distinct loops rather than collapsing everything into one unconstrained agent:

1. **Inner engineering governance (`agent-harness`):** Every code change entered as a scoped ticket (`T-010`–`T-027`), ran pre-build **cross-model ticket review**, built in an isolated git worktree (`gemini-4-neon-high`), passed deterministic `pytest` (`261 → 411` unit tests), passed **cross-family code review** (`claude-sonnet`), checked `[protected]` human approval gates, and passed an inline Stage 6 continuous-metric eval (`recipes-probe`: geometry validity + `guide_tokens` / `guide_lines` footprint) before fast-forward merging onto `main`.
2. **Outer domain hillclimb bench:** After each wave of merged tickets, a fast Tier-1 dev micro-bench ran 3 targeted suites (`revise`, 2-prop `set`, `walk_cycle` `anim`) with dual cross-family blind judges (`opus` + `gemini`), logged structured metrics to a keep/revert ledger, and fed transcript + visual render audits into the next ticket wave. Finally, an **18-run held-out validation** tested unseen tasks (`4`-prop `keep_set`, `guard_idle`, `overhead_slash`) across **3 frontier models** (`Opus`, `Gemini Neon`, `Gemini Hydrogen`).

---

## 2. `agent-harness` Governance Telemetry (`27` Tickets; `18` in Hillclimb Window)

Measured directly from `asset-foundry`'s harness event log across all 27 tickets (`T-001`–`T-027`), the 18-ticket hillclimb window (`T-010`–`T-027`), and the 11-ticket inner dev-loop waves (`T-017`–`T-027`):

| Metric | All Tickets (`T-001`–`T-027`) | Hillclimb Window (`T-010`–`T-027`) | Dev-Loop Waves (`T-017`–`T-027`) |
|---|---:|---:|---:|
| **Tickets merged cleanly** | **`27 / 27`** | **`18 / 18`** | **`11 / 11`** |
| **Deterministic check runs (`pytest`)** | `32 / 32` passed (`4` post-rebase) | `21 / 21` passed (`4` post-rebase) | `12 / 12` passed |
| **Stage 6 inline eval (`recipes-probe`)** | `100%` pass on merge | `100%` pass on merge | `100%` pass on merge |
| **Pre-build ticket reviews catching defects** | **`23 / 27`** (`57` fail rounds / `82`) | **`17 / 18`** (`42` fail rounds / `59`) | **`10 / 11`** (`26` fail rounds / `38`) |
| **Post-build code review Round-1 pass rate** | **`25 / 27` (`93%`)** | **`17 / 18` (`94%`)** | **`10 / 11` (`91%`)** |
| **Protected-path gates triggered** | `2 / 2` paused (`T-014`, `T-025`) | `2 / 2` paused (`T-014`, `T-025`) | `1 / 1` paused (`T-025`) |
| **Build / infra pauses** | `5` early (`T-004`, `T-010`, `T-011`) | `4` early (`T-010`, `T-011`); **`0` on last `16` tickets** | **`0`** |

> [!TIP]
> **Biggest Operational Surprise: Shift Critique *Before* Stage 3**
> Moving cross-model critique into **pre-build ticket review** caught real math, contract, duplication, and test defects on **`17/18` tickets** (`robustness: 23`, `done-when: 23`, `testing: 20`, `eval: 3`, `already-exists: 2`) *before spending a single builder token*. Once tickets cleared pre-build review, **`17/18` builds passed post-build cross-family code review on Round 1**, and the last **16 consecutive tickets (`T-012`–`T-027`) ran with `0` build failures and `0` infra pauses**.

### Concrete Defects Caught by Harness Gates

| Ticket | Gate | What the Harness Caught |
|---|---|---|
| **`T-014`** | `[protected]` human gate | Paused merge for human approval on `harness.toml` and `tools/eval_recipes_probe.py`. |
| **`T-019`** | Pre-build `ticket_review` | Flagged missing intermediate PNG filename contract between Blender render job and PIL sheet composer, plus untested render path. |
| **`T-022`** | Pre-build `ticket_review` | Caught nonexistent `stats.mesh_stats` dictionary keys in test plan and an edge-case zero-crossing assumption in hollow lathe geometry. |
| **`T-024`** | Pre-build `ticket_review` (`already-exists`) | Caught duplicate `compare_image_metrics` proposal because `foundry/lineup.py` already implemented `_compare_image_pair` with the exact contract. |
| **`T-025`** | `[protected]` human gate | Paused merge for human approval on `AGENTS.md`. |
| **`T-027`** | Pre-build `ticket_review` + Round-1 `code_review` | Pre-build caught a weak Blender assertion that would pass on buggy code and an arm-clamp/clearance conflict; Round-1 code review then caught **three silent spec-constant drifts** (`+0.12` vs. `+0.05`, `+0.08/0.10` vs. `+0.05/0.15`, `0.14*w` vs. `0.10*w`) introduced by the builder. |

---

## 3. The Diminishing-Returns Curve (Loops 0–4)

![Hillclimb Diminishing-Returns Curve, Governance Funnel, and Repo Scope](charts/hillclimb-curve.svg)

Every row below is an actual measured checkpoint from the dev micro-bench (`revise`, 2-prop `set`, `walk_cycle` `anim`, `gemini-4-neon-high` builder, dual Opus + Gemini blind judges) anchored against the pre-hillclimb Opus diagnostic pilots (`af-diag-*`):

| Loop | Checkpoint / Tickets | Input Tok (`f/b`) | Total Cost (`f/b`) | Wall Time (`f/b`) | Limits (`f/b`) | x-Fam Q Delta | Decision | What Happened |
|---|---|---:|---:|---:|---:|---:|---|---|
| **Pre-loop** | `af-diag-*` (Opus pilots) | **1.86×–2.18×** | **1.32×–1.49×** | `0.46×–1.00×` | — | `-0.76` / `-0.29` | starting point | 2× discovery-churn tax; more expensive than raw Blender Python |
| **Loop 0** | `exp-000` (`T-010`–`T-016`, Wave 0+1) | `1.59×` | `0.80×` (`0.95×` med) | `0.79×` | `100% / 50%` | `-0.01` | `baseline` | Fast GLB `--export-only`, `ring`/chamfer/lathe, guide briefs (`set` + `anim`) |
| **Loop 1** | `exp-001` (`T-017`–`T-019`, Wave 2A+2B) | **`0.99×`** | **`0.68×`** (`0.73×` med) | `0.76×` | **`50% / 50%`** | `-0.32` | `revert` (limits) | **Huge token drop (`-0.60×`)** via scoped `guide`, `lineup`, `diff`; exposed welded-seam + rig bugs |
| **Loop 2** | **`exp-002` (`T-020`–`T-021`, Wave 2C)** | **`1.09×`** | **`0.70×`** (`$2.45` vs. `$3.52`) | `0.83×` | **`100% / 67%`** | **`+0.00`** (`+0.41` all) | **`keep` (PEAK)** | **Inflection point (~90% of gains):** fixed welded seams, elbow pole, hem skinning, tint sync; `anim` `0.50×` wall & `+0.83` x-fam Q |
| **Loop 3** | `exp-003` (`T-022`–`T-025`, Wave 3) | `1.23×` | `0.89×` (`0.96×` med) | `0.94×` | `100% / 67%` | `-0.16` | `revert` | **Goodhart regression:** new `rgb_l1` comparison metric caused 48 turns pixel-chasing a flawed reference arm; global `bevel` silently exploded tris 4–5× |
| **Loop 4** | `exp-004` (`T-026`–`T-027`, Wave 3B) | `1.08×` | `0.75×` (`$2.64` vs. `$3.52`) | `0.80×` | `100% / 67%` | `+0.00` (`+0.17` all) | **noise floor** | Fixed both Loop 3 traps and edged past Loop 2 (`-0.013` tok, `-0.027` wall), but gains fell below `n = 1` variance |

### Why Diminishing Returns Hit After Loop 2

1. **Structural wins saturate early:** Killing the 2× discovery-churn tax (scoped `foundry guide`, `foundry lineup`/`diff`) and fixing the 6 recurring geometry/rig defects delivered ~90% of the realizable gain in just two measured cycles (`exp-001` → `exp-002`).
2. **Goodhart traps appear once easy wins are gone:** In Loop 3 (`exp-003`), exposing raw `rgb_l1` pixel error caused the agent to spend 48 turns faithfully reproducing a broken `WARN(18)` arm in the reference image instead of shipping a clean rig.
3. **Single-run (`n = 1`) noise dominates micro-tasks:** On tiny dev tasks (1 prop edit, 2-prop set), ~65–70% of wall time is LLM thinking/JSON writing rather than Blender execution, and single-run judge noise is ~±0.3–0.5 (the identical baseline chalice scored `8.65`, `8.42`, and `8.33` across three re-judges). Stopping at Loop 2–4 and moving to **held-out multi-model validation** was the right exit ramp.

---

## 4. Scope Analysis: Entire Repo or Just Probed Features?

Diffing `foundry/**/*.py` across the entire hillclimb window (`c071f919..7161ea84`) proves that **only `21` of `46` modules (`46%`) were touched** — specifically the exact surface exercised by the 3 dev suites:

| Package | Touched / Total | What Improved (Probed) | What Stayed Untouched (0% Probed) |
|---|---:|---|---|
| `foundry/` (core) | **11 / 18** | `build`, `cli`, `geom`, `glb`, `guide`, `lineup`, `profile`, `recipe`, `rules`, `sheet`, `stats` | `assemble`, `blender_run`, `catalog`, `marks`, `rounds`, `style`, `vec` |
| `foundry/anim/` | **4 / 6** | `baker`, `qa`, `sheet`, `spec` | `check`, `generators` |
| `foundry/blender_side/` | **4 / 8** | `anim_job`, `job`, `lineup_job`, `rig_job` | `assemble_job`, `bake`, `bench_job`, `concept_rig_job` |
| `foundry/rig/` | **1 / 3** | `humanoid` | `archetypes`, `from_concept` |
| `foundry/parts/` | **1 / 4** | `primitives` (`lathe`, `block`, `ring`) | `architectural`, `organic`, `weapon` |
| `foundry/review/` | **0 / 1** | — | `server` (human review web UI) |
| `foundry/bench/` | **0 / 6** | *(harness bench core unchanged during hillclimb)* | `judge`, `measure`, `report`, `runner`, `suite`, `usage` |
| **Total** | **`21 / 46` (`46%`)** | **Dev-suite prop/set/rig/anim path** | **`25 / 46` (`54%`) untouched** |

**Takeaway:** Eval-driven self-improvement is laser-scoped to the probe surface. Once narrow probes saturate, continuing to loop polishes noise instead of covering the remaining 54% of the codebase.

---

## 5. Held-Out Validation Across 3 Frontier Models (`18` Unseen Runs)

To verify that gains tuned on `gemini-4-neon-high` genuinely generalized (and did not overfit the dev micro-bench), we ran an **18-run held-out validation** (`0` infra errors, dual Opus + Gemini blind judges) across **Opus** (`claude opus:high`), **Gemini Neon** (`gemini-4-neon-high`), and **Gemini Hydrogen** (`gemini-4-hydrogen-high`) on two unseen moat suites:

![Held-Out Generalization Validation Across 3 Frontier Models](charts/heldout-3model.svg)

### Suite A: Held-Out 4-Prop Matching Set (`keep_set`, `6` runs)

Exact apples-to-apples prompt and mesh limits against pre-hillclimb `af-diag-set` (`chalice`, `lantern`, `pillar`, `crate`; inter-judge agreement: **`Spearman ρ = 0.87`, `MAE = 0.47`**).

| Model | Cost (`f/b`) | Tokens (`f/b`) | Out Tok (`f/b`) | Wall Time (`f/b`) | Tool Errs (`f/b`) | Mesh Limits (`f/b`) | x-Fam Q (`f/b`) | All-Judge Q (`f/b`) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **Opus *(pre-hillclimb `af-diag-set`)*** | `1.35×` (`$1.69` vs. `$1.25`) | `2.18×` | `0.89×` | `0.46×` (`6.7m` vs. `14.6m`) | `0` / `0` | `fail` / `fail` | `8.50` / `9.00` (`-0.50`) | `8.54` / `8.64` (`-0.10`) |
| **Opus *(post-hillclimb)*** | **`0.48×`** (`$0.86` vs. `$1.80`) | **`0.51×`** | **`0.40×`** | **`0.40×`** (`3.2m` vs. `8.0m`) | **`0`** / `1` | **`4/4` / `0/4`** | `6.83` / `8.50` (`-1.67`) | `7.00` / `8.17` (`-1.17`) |
| **Gemini Neon** | — | **`0.74×`** | `0.99×` | **`0.89×`** (`9.3m` vs. `10.5m`) | **`0`** / `3` | **`4/4` / `4/4`** | **`8.17` / `8.17` (`+0.00`)** | `8.33` / `8.67` (`-0.34`) |
| **Gemini Hydrogen** | — | `1.60×` | `1.16×` | `1.23×` (`5.3m` vs. `4.3m`) | `3` / `2` | **`4/4` / `3/4`** | `7.67` / `8.00` (`-0.33`) | `7.50` / `8.08` (`-0.58`) |

- **Clear wins:** `foundry` passed **`12/12` props (`100%`)** across all 3 models vs. **`7/12` (`58%`)** for raw Blender Python (Opus baseline failed `closed` on **`4/4`** props; Hydrogen baseline failed `closed` on `pillar.glb`). On Opus, the hillclimb flipped cost from **`1.35× → 0.48×`** (`-64%` relative) and tokens from **`2.18× → 0.51×`** (`-77%` relative). On Neon, `foundry` hit **exact cross-family quality parity (`8.17 vs. 8.17`)** at `0.74×` tokens and `0` tool errors.
- **Honest trade-offs:** Opus `foundry` stopped after just `3` visual looks (`18` turns, `3.2 min`), producing clean closed meshes (`4/4`) at the cost of plainer detailing on the crate and pillar (`7.00` vs. `8.17`). Gemini Hydrogen showed model-specific prompt variance (`1.60×` tokens, `28` vs. `23` turns, `3` tool errors) despite passing `4/4` limits where its baseline failed.

### Suite B: Held-Out Unseen Rigged Animations (`guard_idle` + `overhead_slash`, `12` runs)

Both clips were strictly excluded from the hillclimb dev loop (`walk_cycle` only). All `12/12` runs delivered valid rigged `.glb` clips.

| Model | Cost (`f/b`, med) | Tokens (`f/b`, med) | Out Tok (`f/b`, med) | Wall Time (`f/b`, med) | Tool Errs (`f/b`, med) | x-Fam Q (`f/b`) | All-Judge Q (`f/b`) |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Opus** | **`0.73×`** (`$1.50` vs. `$2.05`) | `1.27×` (`0.32×` idle / `2.56×` slash) | **`0.46×`** | **`0.70×`** (`5.8m` vs. `8.3m`) | **`0`** / `2` | **`7.58` / `6.33` (`+1.25`)** | **`7.38` / `6.46` (`+0.92`)** |
| **Gemini Neon** | — | **`0.77×`** | **`0.51×`** | **`0.68×`** (`6.7m` vs. `9.8m`) | **`0`** / `4` | **`6.75` / `6.75` (`+0.00`)** | `7.25` / `7.46` (`-0.21`) |
| **Gemini Hydrogen** | — | **`0.59×`** | **`0.57×`** | **`0.47×`** (`5.9m` vs. `12.6m`) | **`0`** / `2` | **`6.50` / `6.00` (`+0.50`)** | **`7.00` / `6.38` (`+0.62`)** |

- **Clear wins:** Every model was **30–53% faster** (`guard_idle` on Opus: **`2.0m` vs. `8.1m` = `0.25×`**, `$0.64` vs. `$2.08`), cut **output tokens roughly in half (`0.46×–0.57×`)**, eliminated tool errors (**`0` median vs. `2–4` raw**), and **won or tied on cross-family quality (`+1.25` Opus, `+0.50` Hydrogen, `+0.00` Neon)**. Opus `foundry` won both unseen clips on both judges and achieved the suite's top score (`7.75` on `overhead_slash`).
- **Honest caveats:** Inter-judge rank agreement on static motion strips was noisy (`MAE = 0.89`, `Spearman ρ = 0.02`, `n = 12`), animation reference strips were self-rendered by the foundry rig, Opus spent `69` turns / `4.44M` tokens (`$2.37` vs. `$2.03`) polishing `overhead_slash` to its `7.75` top score, and cell sample size is `n = 1`.

---

*Continue to [03 — Operational Playbook & Evidence-First Standard](03-playbook-and-standard.md) →*
