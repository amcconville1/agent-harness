# AGENTS.md — agent-harness

Rules for any agent or person editing this repo. Read `README.md` first.

## Keep it tiny and agnostic

- **No project names or engine assumptions.** Nothing in `harness/` may name a specific project, game, engine, or language-only toolchain. All project specifics live in the target repo's `harness.toml`.
- **Vendor-neutral.** Never hardcode one AI vendor, model family list, or vendor-specific folder (`.claude/`, `.cursor/`, `.gemini/`). Every agent CLI plugs in through `harness/runners.py` and `[runners.*]` in `harness.toml`.
- **Simplicity budget (Decision Ladder):** Before adding code, ask:
  1. Does this feature truly need to exist?
  2. Does git, Python stdlib, or an existing module already solve it?
  3. Can we delete or simplify existing code instead?
  A change that takes a file past 300 lines or a function past 50, or adds to one already past it, says why in the PR description or splits it. Zero external runtime dependencies.
- **No security theater.** Git branches, deterministic project checks, and `[protected]` human approval gates are the boundary. Do not add tripwires, hash-audits of home directories, or self-policing meta-agents.
- **Tests first.** Every behaviour change gets a fast test in `tests/` using pure-function unit tests where possible and temp git repos with the `shell` mock runner for end-to-end paths (new test files should run in a few seconds via `pytest tests/<file>.py -q`).
- **Commits:** module prefix (`feat(loop): ...`, `fix(board): ...`), under 72 chars, one author (no AI attribution lines).
