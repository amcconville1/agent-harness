---
name: repo-setup
description: Onboard any git repository onto agent-harness — configure runners/tiers, checks, protected paths, .gitignore, optional inline evals, and the post-merge self-improvement ledger. Use when initializing harness.toml or troubleshooting first-run setup.
---

# Repo Setup (Onboarding a Repository)

Walk these steps in order to take any git repo from zero to a working build → check → review → eval → ledger loop.

## 1. Initialize & Ignore Local State
```bash
harness init
```
- Add `.harness/` to `.gitignore` so run logs, state files, baselines, and `ledger.jsonl` stay untracked.
- Ensure every file listed in `[project].docs` (default `["AGENTS.md"]`) exists, or point `docs` to your repo's existing conventions doc.

## 2. Match `[tiers.*]` to Installed CLIs
Run `harness doctor` first to see which runners (`claude`, `gemini`, `codex`, `cursor`) are installed and on `PATH`.
- `harness init` starts with `gemini` + `claude` defaults — update `[tiers.build]`, `[tiers.review]`, `[tiers.fast]`, and (optional) `[tiers.eval]` to CLIs that report `OK`.
- With `[review].require_different = true` (default), `build` and `review` must use a different `(runner, model)` pair (either two different CLIs, or two different models on the same CLI).

## 3. Configure Checks & Protected Paths
- Replace or extend `[[checks]]` with fast, deterministic commands (tests, typecheck, lint) that pass on a clean tree.
- Add repo-critical files (`harness.toml`, `AGENTS.md`, CI configs, and any eval scripts) to `[protected].paths` so edits pause in `needs-human`.

## 4. Enable Stage 6 Evals & Self-Improvement *(optional)*
To turn on inline regression gating and the post-merge ledger:
1. Enable `[eval]`, `[ledger]`, and `[self_improve]` (`mode = "propose"` keeps follow-ups human-gated; `max_depth = 1` prevents self-improvement loops), and define an `inline = true` suite under `[[evals]]` (see `skills/eval-design/SKILL.md`).
2. Add your eval script path to `[protected].paths` and confirm `harness doctor` reports it as `protected`.
3. Commit your setup so the tree is clean, then record the initial baseline:
   ```bash
   harness eval --suite <name> --baseline
   ```
4. In tickets (`tasks/T-NNN.md`), include an `## Eval Plan` section with `- Hypothesis: ...` inside `<details><summary>Agent Context</summary>` so `predicted_outcome` is captured in `ledger.jsonl`.

## 5. Run the First End-to-End Task
```bash
harness task new "Small scoped task"
# Edit tasks/T-001.md (replace template placeholders), then:
harness task ready T-001
harness run T-001
```
- After a merge triggers reflection (eval regression or `>= reflect_on_review_rounds`), run `harness ledger reflect`, then inspect proposals with `harness ledger proposals` or `harness board` (configured via `[board].port`, or `harness --project <path> board`).
- Approve paused gates via Mission Control or `harness task approve <id>`.
