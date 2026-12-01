---
name: minimal-code
description: Enforce senior-engineer simplicity and YAGNI before writing or reviewing code. Use when designing features, refactoring, or auditing codebases to prevent AI over-engineering, duplicate helpers, and bloated abstractions. Do not use for trivial 1-line typo fixes.
---

# Minimal Code (Decision Ladder)

The best code is the code you never had to write. Before adding any file, module, class, or helper, walk this ladder in order:

1. **Does it need to exist?** Re-read the user's actual request. Cut speculative configurability, "future-proof" layers, and meta-tooling nobody asked for.
2. **Does the codebase already solve it?** Search first. Extend the existing owner instead of adding a sibling helper or `_v2` copy.
3. **Does the platform or stdlib solve it?** Prefer native git, stdlib, HTML/CSS, or engine primitives over custom frameworks.
4. **Write the smallest boring solution.** Prefer flat functions, data over code, and deleting dead paths over guarding them.

## Concrete Limits (Flag in Reviews)

- **File > 300 lines or function > 50 lines:** justify or split.
- **New dependency or new abstraction for 1 caller:** reject until a second real caller exists.
- **Net-positive refactor:** a cleanup that adds more lines than it removes needs an explicit reason.
- **Security theater:** never build complex runtime policing that an agent with shell access can bypass; rely on git branches, deterministic tests, and protected-path review gates.
