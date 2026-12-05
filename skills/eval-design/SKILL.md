---
name: eval-design
description: Design project-agnostic effectiveness evals, North-Star KPIs, counter-metrics, tolerance bands, and [[evals]] blocks for harness.toml. Use when onboarding any repo onto standalone or Stage 6 evaluation.
---

# Eval Design (KPI & Suite Setup)

An eval answers *"did this change actually improve the product?"* — not just *"do unit tests pass?"*. Walk these five steps when setting up `[[evals]]` in any repository:

## 1. Pick 2–4 North-Star KPIs (with direction)
Choose measurable domain outcomes and declare whether each is `higher` or `lower`:
- **CLI / developer / agent tool:** delivery rate (`higher`), turns (`lower`), wall-clock or cost (`lower`), tool errors (`lower`), output quality (`higher`).
- **Simulation / interactive app:** frame-time p99 (`lower`), headless invariant pass rate (`higher`), NaN/stuck count (`lower`).
- **Backend / web service:** p95 latency (`lower`), error rate (`lower`), query count / memory (`lower`), E2E pass rate (`higher`).
- **Library / compiler / pipeline:** throughput (`higher`), binary/bundle size (`lower`), held-out accuracy (`higher`).

## 2. Pair Every KPI with a Counter-Metric
Never optimize one metric in isolation. Pair speed/cost with quality or correctness, and pair feature quality with complexity/size so regressions cannot hide behind a single number.

## 3. Calibrate Tolerance Empirically
Run the eval script several times on an **unchanged** tree before setting `tolerance`. Set `tolerance` strictly above the observed noise spread so unchanged runs read `neutral` rather than flaking into `regressed`.

## 4. Guard Against Validity Traps
Name the easiest way the eval could lie (e.g., testing on training examples, scoring the wrong artifact, missing files, or running too few samples) and enforce it in the script:
- Set `valid: false` whenever preconditions fail.
- List key output files in `artifacts` (relative to eval `cwd`) so missing or empty files fail as `invalid-eval`.
- Guidance: `min_samples = 1` is only for zero-variance deterministic probes; stochastic, LLM, or wall-clock suites should use `min_samples >= 3`.

## 5. Emit the Harness Eval Contract
Read `HARNESS_EVAL_OUT` from the environment and write a single JSON object (stdout is never parsed):

```json
{
  "schema": 1,
  "suite": "fast-probe",
  "valid": true,
  "sample_size": 3,
  "metrics": {"quality_score": 8.4, "median_turns": 14},
  "artifacts": ["eval/report.json"],
  "notes": ["optional summary"]
}
```

Add the eval script path to `[protected].paths` in `harness.toml` so builders cannot weaken their own grading script, and run `harness doctor` to verify.
