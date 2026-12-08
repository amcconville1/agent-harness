"""Load and validate a project's `harness.toml`."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import tomllib


DEFAULT_CONFIG_NAME = "harness.toml"


@dataclass(frozen=True)
class RunnerSpec:
    name: str
    kind: str  # "gemini" | "claude" | "codex" | "cursor" | "shell"
    command: str
    args: tuple[str, ...] = ()
    env_drop: tuple[str, ...] = ()


@dataclass(frozen=True)
class TierTarget:
    runner: str
    model: str
    strategy: str = "fallback"
    fallbacks: tuple[TierTarget, ...] = ()

    @property
    def candidates(self) -> tuple[TierTarget, ...]:
        return tuple(dict.fromkeys(TierTarget(t.runner, t.model) for t in (self, *self.fallbacks)))


@dataclass(frozen=True)
class CheckSpec:
    name: str
    command: str
    cwd: str = "."
    timeout_s: int = 300
    gpu: bool = False
    continue_on_fail: bool = False


@dataclass(frozen=True)
class MetricSpec:
    direction: str  # "higher" | "lower"
    tolerance: float = 0.0


@dataclass(frozen=True)
class EvalSpec:
    name: str
    command: str
    cwd: str = "."
    timeout_s: int = 180
    min_samples: int = 1
    gpu: bool = False
    inline: bool = False
    metrics: dict[str, MetricSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class HarnessConfig:
    root: Path
    project_name: str
    focus_branch: str = "main"
    worktree_dir: Path = field(default_factory=lambda: Path("../.worktrees"))
    tasks_dir: str = "tasks"
    state_dir: str = ".harness"
    docs: tuple[str, ...] = ("AGENTS.md",)
    protected: tuple[str, ...] = ("harness.toml", "AGENTS.md")
    checks: tuple[CheckSpec, ...] = ()
    evals: tuple[EvalSpec, ...] = ()
    runners: dict[str, RunnerSpec] = field(default_factory=dict)
    tiers: dict[str, TierTarget] = field(default_factory=dict)
    review_max_rounds: int = 3
    review_require_different: bool = True
    review_skip_below_lines: int = 0
    review_only_paths: tuple[str, ...] = ()
    visual_gate_paths: tuple[str, ...] = ()
    ticket_rules: str = ""
    require_ticket_review: bool = False
    ticket_review_max_rounds: int = 2
    auto_revise_ticket: bool = False
    build_max_attempts: int = 3
    agent_timeout_s: int = 1800
    concurrency: int = 2
    gpu_checks_enabled: bool = False
    loop_env: dict[str, str] = field(default_factory=dict)
    board_port: int = 8765
    extensions: dict[str, str] = field(default_factory=dict)
    pr_enabled: bool = False
    pr_command: str = "gh"
    pr_remote: str = "origin"
    pr_draft: bool = True
    pr_auto_merge: bool = True
    pr_merge_method: str = "squash"
    pr_delete_branch: bool = True
    eval_enabled: bool = False
    eval_require_eval_plan: bool = False
    eval_soft_gate_on_regression: bool = True
    ledger_enabled: bool = False
    ledger_path: str = ""
    ledger_reflect_on_review_rounds: int = 2
    ledger_learned_doc: str = ""
    self_improve_mode: str = "propose"
    self_improve_max_depth: int = 1

    @property
    def tasks_path(self) -> Path:
        return self.root / self.tasks_dir

    @property
    def state_path(self) -> Path:
        return self.root / self.state_dir

    @property
    def artifacts_path(self) -> Path:
        return self.state_path / "artifacts"

    @property
    def summaries_path(self) -> Path:
        return self.state_path / "summaries"

    @property
    def resolved_ledger_path(self) -> Path:
        if not self.ledger_path:
            return self.state_path / "ledger.jsonl"
        p = Path(self.ledger_path)
        return p if p.is_absolute() else (self.root / p).resolve()

    @property
    def resolved_worktree_dir(self) -> Path:
        if self.worktree_dir.is_absolute():
            return self.worktree_dir
        return (self.root / self.worktree_dir).resolve()


DEFAULT_RUNNERS: dict[str, RunnerSpec] = {
    "gemini": RunnerSpec("gemini", "gemini", "gemini"),
    "claude": RunnerSpec("claude", "claude", "claude"),
    "codex": RunnerSpec("codex", "codex", "codex"),
    "cursor": RunnerSpec("cursor", "cursor", "agent"),
}


class ConfigError(ValueError):
    """Raised when harness.toml is missing or malformed."""


def find_project_root(start: Path | None = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / DEFAULT_CONFIG_NAME).is_file():
            return candidate
    raise ConfigError(f"No {DEFAULT_CONFIG_NAME} found from {cur} upward. Run `harness init`.")


def _parse_tier_entry(spec: object, runners: dict[str, RunnerSpec], label: str) -> TierTarget:
    if not isinstance(spec, dict) or not spec.get("runner") or not spec.get("model"):
        raise ConfigError(f"{label} requires `runner` and `model`")
    runner_name = str(spec["runner"])
    if runner_name not in runners:
        raise ConfigError(f"{label} references unknown runner {runner_name!r}")
    return TierTarget(runner=runner_name, model=str(spec["model"]))


def load_config(root: Path | None = None) -> HarnessConfig:
    project_root = root.resolve() if root else find_project_root()
    cfg_path = project_root / DEFAULT_CONFIG_NAME
    if not cfg_path.is_file():
        raise ConfigError(f"Missing {cfg_path}. Run `harness init` to create one.")
    try:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {cfg_path}: {exc}") from exc

    proj = raw.get("project", {})
    if not isinstance(proj, dict) or not proj.get("name"):
        raise ConfigError(f"{cfg_path}: [project].name is required")

    runners = dict(DEFAULT_RUNNERS)
    for name, spec in raw.get("runners", {}).items():
        if not isinstance(spec, dict):
            raise ConfigError(f"[runners.{name}] must be a table")
        kind = str(spec.get("kind", name))
        if kind not in ("gemini", "claude", "codex", "cursor", "shell"):
            raise ConfigError(f"[runners.{name}].kind={kind!r} not in gemini|claude|codex|cursor|shell")
        cmd = str(spec.get("command", name))
        args = tuple(str(a) for a in spec.get("args", []))
        env_drop = tuple(str(e) for e in spec.get("env_drop", []))
        runners[name] = RunnerSpec(name=name, kind=kind, command=cmd, args=args, env_drop=env_drop)

    tiers: dict[str, TierTarget] = {}
    for tier_name, spec in raw.get("tiers", {}).items():
        base = _parse_tier_entry(spec, runners, f"[tiers.{tier_name}]")
        strategy = spec.get("strategy", "fallback")
        if not isinstance(strategy, str) or strategy not in ("fallback", "alternate"):
            raise ConfigError(f"[tiers.{tier_name}].strategy={strategy!r} not in fallback|alternate")
        raw_fb = spec.get("fallbacks", [])
        if not isinstance(raw_fb, list):
            raise ConfigError(f"[tiers.{tier_name}].fallbacks must be a list of tables")
        fbs = tuple(_parse_tier_entry(fb, runners, f"[tiers.{tier_name}].fallbacks") for fb in raw_fb)
        tiers[tier_name] = TierTarget(base.runner, base.model, strategy=strategy, fallbacks=fbs)

    checks: list[CheckSpec] = []
    for entry in raw.get("checks", []):
        if not isinstance(entry, dict) or not entry.get("name") or not entry.get("command"):
            raise ConfigError("Each [[checks]] entry requires `name` and `command`")
        checks.append(
            CheckSpec(
                name=str(entry["name"]),
                command=str(entry["command"]),
                cwd=str(entry.get("cwd", ".")),
                timeout_s=int(entry.get("timeout_s", 300)),
                gpu=bool(entry.get("gpu", False)),
                continue_on_fail=bool(entry.get("continue_on_fail", False)),
            )
        )

    evals: list[EvalSpec] = []
    seen_evals: set[str] = set()
    for entry in raw.get("evals", []):
        if not isinstance(entry, dict) or not entry.get("name") or not entry.get("command"):
            raise ConfigError("Each [[evals]] entry requires `name` and `command`")
        ename = str(entry["name"])
        if ename in seen_evals:
            raise ConfigError(f"Duplicate [[evals]] name: {ename!r}")
        seen_evals.add(ename)
        raw_metrics = entry.get("metrics", {})
        if not isinstance(raw_metrics, dict):
            raise ConfigError(f"[[evals]] {ename!r}: `metrics` must be a table")
        metrics: dict[str, MetricSpec] = {}
        for mname, mspec in raw_metrics.items():
            if not isinstance(mspec, dict):
                raise ConfigError(f"[[evals]] {ename!r}.metrics.{mname} must be a table")
            direction = str(mspec.get("direction", ""))
            if direction not in ("higher", "lower"):
                raise ConfigError(f"[[evals]] {ename!r}.metrics.{mname}.direction must be 'higher' or 'lower'")
            raw_tol = mspec.get("tolerance", 0.0)
            if isinstance(raw_tol, bool) or not isinstance(raw_tol, (int, float)) or not math.isfinite(raw_tol) or raw_tol < 0:
                raise ConfigError(f"[[evals]] {ename!r}.metrics.{mname}.tolerance must be a finite number >= 0")
            metrics[str(mname)] = MetricSpec(direction=direction, tolerance=float(raw_tol))
        is_inline = bool(entry.get("inline", False))
        if is_inline and any(e.inline for e in evals):
            raise ConfigError("At most one [[evals]] entry may set `inline = true`")
        evals.append(
            EvalSpec(
                name=ename,
                command=str(entry["command"]),
                cwd=str(entry.get("cwd", ".")),
                timeout_s=max(1, int(entry.get("timeout_s", 180))),
                min_samples=max(1, int(entry.get("min_samples", 1))),
                gpu=bool(entry.get("gpu", False)),
                inline=is_inline,
                metrics=metrics,
            )
        )

    eval_cfg = raw.get("eval", {})
    if not isinstance(eval_cfg, dict):
        raise ConfigError("[eval] must be a table")
    ledger_cfg = raw.get("ledger", {})
    if not isinstance(ledger_cfg, dict):
        raise ConfigError("[ledger] must be a table")
    raw_learned = ledger_cfg.get("learned_doc", "")
    if not isinstance(raw_learned, str):
        raise ConfigError("[ledger].learned_doc must be a string")
    learned_doc = raw_learned.strip()
    docs = list(dict.fromkeys(str(d) for d in proj.get("docs", ["AGENTS.md"])))
    if learned_doc:
        from .learned import resolve_repo_doc
        try:
            target = resolve_repo_doc(project_root, learned_doc)
        except ValueError as exc:
            raise ConfigError(f"[ledger].learned_doc: {exc}") from exc
        if target.is_file() and not any((project_root / d).resolve() == target for d in docs):
            docs.append(learned_doc)
    si_cfg = raw.get("self_improve", {})
    if not isinstance(si_cfg, dict):
        raise ConfigError("[self_improve] must be a table")
    si_mode = str(si_cfg.get("mode", "propose"))
    if si_mode not in ("off", "propose", "draft"):
        raise ConfigError(f"[self_improve].mode={si_mode!r} not in off|propose|draft")

    review = raw.get("review", {})
    raw_only_paths = review.get("only_paths", [])
    if not isinstance(raw_only_paths, list):
        raise ConfigError("[review].only_paths must be a list of globs")
    loop = raw.get("loop", {})
    raw_loop_env = loop.get("env", {})
    if not isinstance(raw_loop_env, dict):
        raise ConfigError("[loop.env] must be a table of string key/value pairs")
    loop_env = {str(k): str(v) for k, v in raw_loop_env.items()}
    board = raw.get("board", {})
    extensions = {str(k): str(v) for k, v in raw.get("extensions", {}).items()}
    pr = raw.get("pr", {})
    if not isinstance(pr, dict):
        raise ConfigError("[pr] must be a table")
    pr_merge_method = str(pr.get("merge_method", "squash"))
    if pr_merge_method not in ("squash", "rebase", "merge"):
        raise ConfigError(f"[pr].merge_method={pr_merge_method!r} not in squash|rebase|merge")

    return HarnessConfig(
        root=project_root,
        project_name=str(proj["name"]),
        focus_branch=str(proj.get("focus_branch", "main")),
        worktree_dir=Path(str(proj.get("worktree_dir", f"../{proj['name']}-worktrees"))),
        tasks_dir=str(proj.get("tasks_dir", "tasks")),
        state_dir=str(proj.get("state_dir", ".harness")),
        docs=tuple(docs),
        protected=tuple(str(p) for p in raw.get("protected", {}).get("paths", ["harness.toml", "AGENTS.md"])),
        checks=tuple(checks),
        evals=tuple(evals),
        runners=runners,
        tiers=tiers,
        review_max_rounds=max(1, int(review.get("max_rounds", 3))),
        review_require_different=bool(review.get("require_different", True)),
        review_skip_below_lines=max(0, int(review.get("skip_below_lines", 0))),
        review_only_paths=tuple(str(p) for p in raw_only_paths),
        visual_gate_paths=tuple(str(p) for p in review.get("visual_gate_paths", [])),
        ticket_rules=str(review.get("ticket_rules", "")),
        require_ticket_review=bool(review.get("require_ticket_review", False)),
        ticket_review_max_rounds=max(1, int(review.get("ticket_max_rounds", 2))),
        auto_revise_ticket=bool(review.get("auto_revise_ticket", False)),
        build_max_attempts=max(1, int(loop.get("build_max_attempts", 3))),
        agent_timeout_s=max(10, int(loop.get("agent_timeout_s", 1800))),
        concurrency=max(1, int(loop.get("concurrency", 2))),
        gpu_checks_enabled=bool(loop.get("gpu_checks_enabled", False)),
        loop_env=loop_env,
        board_port=int(board.get("port", 8765)),
        extensions=extensions,
        pr_enabled=bool(pr.get("enabled", False)),
        pr_command=str(pr.get("command", "gh")),
        pr_remote=str(pr.get("remote", "origin")),
        pr_draft=bool(pr.get("draft", True)),
        pr_auto_merge=bool(pr.get("auto_merge", True)),
        pr_merge_method=pr_merge_method,
        pr_delete_branch=bool(pr.get("delete_branch", True)),
        eval_enabled=bool(eval_cfg.get("enabled", False)),
        eval_require_eval_plan=bool(eval_cfg.get("require_eval_plan", False)),
        eval_soft_gate_on_regression=bool(eval_cfg.get("soft_gate_on_regression", True)),
        ledger_enabled=bool(ledger_cfg.get("enabled", False)),
        ledger_path=str(ledger_cfg.get("path", "")),
        ledger_reflect_on_review_rounds=max(1, int(ledger_cfg.get("reflect_on_review_rounds", 2))),
        ledger_learned_doc=learned_doc,
        self_improve_mode=si_mode,
        self_improve_max_depth=max(0, int(si_cfg.get("max_depth", 1))),
    )


STARTER_TOML = """# Project configuration for agent-harness (keep project specifics here, never in harness code).

[project]
name = "{name}"
focus_branch = "{branch}"
worktree_dir = "../{name}-worktrees"
tasks_dir = "tasks"
state_dir = ".harness"
docs = ["AGENTS.md"]

[protected]
# Changes touching these globs pause for human approval before merging.
paths = ["harness.toml", "AGENTS.md"]

[loop]
concurrency = 2
build_max_attempts = 3
gpu_checks_enabled = false

[review]
max_rounds = 3
require_different = true
# Globs that pause for visual/feel review in Mission Control after automated checks + review pass.
# visual_gate_paths = ["assets/**", "scenes/**"]
require_ticket_review = false
ticket_max_rounds = 2
auto_revise_ticket = false
# ticket_rules = "docs/rules/ticket-bar.md"

[board]
port = 8765

# Optional automated PR lifecycle via `gh` CLI (requires one-time `gh auth login`).
# [pr]
# enabled = false
# command = "gh"
# remote = "origin"
# draft = true
# auto_merge = true
# merge_method = "squash"
# delete_branch = true

# Map capability tiers to any configured runner + model (gemini, claude, codex, cursor, shell).
[tiers.build]
runner = "gemini"
model = "gemini-2.5-pro"

[tiers.review]
runner = "claude"
model = "sonnet"

[tiers.fast]
runner = "gemini"
model = "gemini-2.5-flash"

# Project checks run after every build attempt (add more [[checks]] blocks as needed).
[[checks]]
name = "tests"
command = "python -m pytest -q"
timeout_s = 120

# Optional Stage 6 inline eval gate and standalone eval suites (`harness eval --suite <name>`).
# Scripts read HARNESS_EVAL_OUT from the environment and write JSON there.
# [eval]
# enabled = false
# soft_gate_on_regression = true
# [ledger]
# enabled = false
# reflect_on_review_rounds = 2
# [[evals]]
# name = "fast-probe"
# inline = true
# command = "python scripts/eval_probe.py"
# timeout_s = 180
# min_samples = 1
# [evals.metrics]
# quality_score = {{ direction = "higher", tolerance = 0.2 }}
"""
