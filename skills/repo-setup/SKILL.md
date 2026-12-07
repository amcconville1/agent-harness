---
name: repo-setup
description: Onboard any git repository onto agent-harness — inspect the repo to configure runners/tiers, checks, protected paths, .gitignore, optional inline evals, and the post-merge self-improvement ledger. Use when initializing harness.toml or troubleshooting first-run setup.
---

# Repo Setup (Onboarding a Repository)

Walk these steps in order to take any git repo from zero to a working build → check → review → eval → ledger loop. When running as an agent, inspect the repository files at each step and verify every command before moving on.

## 1. Initialize, Check Base Branch & Ignore Local State
```bash
harness init
```
- Confirm `[project].focus_branch` matches the branch tasks should merge into (`harness init` defaults to the currently checked-out branch, and the repo needs at least one commit on it).
- Add `.harness/` to `.gitignore` so run logs, state files, baselines, and `ledger.jsonl` stay untracked.
- Inspect existing repo docs (`AGENTS.md`, `README.md`, contributing/architecture guides) and point `[project].docs` at real files — or create a short `AGENTS.md` with project conventions.

## 2. Match `[tiers.*]` to Installed CLIs
Run `harness doctor` to see which runners (`claude`, `gemini`, `codex`, `cursor`) report `OK` and surface any setup warnings.
- `harness init` starts with `gemini` + `claude` defaults — update `[tiers.build]`, `[tiers.review]`, and `[tiers.fast]` to CLIs that report `OK` (optional `[tiers.eval]` is only for `harness ledger reflect`, which otherwise falls back to `review`/`fast`).
- For multi-runner pools or quota resilience, add `fallbacks = [{ runner = "...", model = "..." }]` and optionally `strategy = "alternate"` on any tier (quota hits automatically record cooldowns in `.harness/cooldowns.json` and fail over).
- With `[review].require_different = true` (default), every `[tiers.build]` candidate needs at least one distinct `(runner, model)` candidate in `[tiers.review]` (two different CLIs, or two different models on the same CLI).

## 3. Configure Checks, Protected Paths & Commit Setup
- Inspect build/test configs and CI workflows to replace or extend `[[checks]]` with fast, deterministic commands (tests, typecheck, lint), then **run each command locally** to confirm it passes on a clean tree.
- Add repo-critical files (`harness.toml`, `AGENTS.md`, CI configs, lockfiles/migrations, and any eval scripts) to `[protected].paths` (and optional visual/UI globs to `[review].visual_gate_paths`) so edits pause in `needs-human`.
- Commit `harness.toml`, `.gitignore`, and any new docs onto `focus_branch` so worktrees see the setup and Stage 6 merge does not fail on uncommitted tracked changes.
- Re-run `harness doctor` and confirm zero setup warnings.

## 4. Enable Stage 6 Evals & Self-Improvement *(optional)*
To turn on inline regression gating and the post-merge ledger:
1. Set `enabled = true` under `[eval]` and `[ledger]` (`[self_improve]` already defaults to `mode = "propose"` and `max_depth = 1` to keep follow-ups human-gated and loop-free), and define an `inline = true` suite under `[[evals]]` (see [eval-design](../eval-design/SKILL.md)).
2. Add your eval script path to `[protected].paths` and confirm `harness doctor` reports it as `protected`.
3. Commit your eval script and `harness.toml` changes so the tree is clean, then record the initial baseline:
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
- Triage paused gates and drafts from the terminal with `harness inbox` and `harness task show <id>`, or approve via Mission Control (`harness board`, port set by `[board].port`, or `harness --project <path> board`) or `harness task approve <id>`.
- After a merge triggers reflection (eval regression or `>= reflect_on_review_rounds`), run `harness ledger reflect`, then inspect proposals with `harness ledger proposals` or Mission Control.
