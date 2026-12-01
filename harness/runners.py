"""Vendor-agnostic CLI runner adapters (gemini, claude, codex, cursor, shell)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from .config import RunnerSpec


@dataclass(frozen=True)
class RunResult:
    ok: bool
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    runner: str
    model: str
    cost_usd: float | None = None
    timed_out: bool = False


def resolve_command(command: str) -> str:
    """Resolve CLI shims cleanly on Windows (prefer .exe/.cmd over extensionless npm shims)."""
    found = shutil.which(command)
    if not found:
        return command
    p = Path(found)
    if os.name == "nt" and p.suffix == "":
        for ext in (".exe", ".cmd", ".bat"):
            cand = p.with_suffix(ext)
            if cand.is_file():
                return str(cand)
    return found


def build_argv(spec: RunnerSpec, model: str, readonly: bool, prompt_file: Path) -> tuple[list[str], bool]:
    """Return (argv, pass_prompt_on_stdin). Keeps vendor CLI details isolated here."""
    extra = list(spec.args)
    cmd = spec.command if spec.kind == "shell" else resolve_command(spec.command)
    if spec.kind == "gemini":
        argv = [cmd, "-m", model, "-p", "", *extra]
        if not readonly and "--yolo" not in extra and "-y" not in extra:
            argv.append("--yolo")
        return argv, True
    if spec.kind == "claude":
        argv = [cmd, "-p", "--model", model, "--output-format", "json", *extra]
        if not readonly and "--permission-mode" not in extra:
            argv.extend(["--permission-mode", "acceptEdits"])
        return argv, True
    if spec.kind == "codex":
        sandbox = "read-only" if readonly else "workspace-write"
        argv = [cmd, "exec", "--model", model, "--sandbox", sandbox, *extra, "-"]
        return argv, True
    if spec.kind == "cursor":
        argv = [cmd, "-p", "--model", model, *extra]
        return argv, True
    if spec.kind == "shell":
        # Template args support {model}, {prompt_file}, {readonly}
        formatted = [
            a.format(model=model, prompt_file=str(prompt_file), readonly=str(readonly).lower())
            for a in extra
        ]
        return [cmd, *formatted], False
    raise ValueError(f"Unsupported runner kind: {spec.kind}")


def parse_runner_output(kind: str, stdout: str) -> tuple[str, float | None]:
    """Unwrap structured runner envelopes (e.g. claude --output-format json) into (text, cost_usd)."""
    if kind != "claude" or not stdout.strip():
        return stdout, None
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout, None
    if not isinstance(data, dict):
        return stdout, None
    val = data.get("total_cost_usd") or data.get("cost_usd")
    cost = float(val) if isinstance(val, (int, float)) else None
    result = data.get("result")
    text = result if isinstance(result, str) else stdout
    return text, cost


def parse_cost_usd(kind: str, stdout: str) -> float | None:
    """Best-effort observability extraction of reported USD cost; never fails a run."""
    _, cost = parse_runner_output(kind, stdout)
    return cost


def runner_available(spec: RunnerSpec) -> bool:
    if spec.kind == "shell":
        return bool(shutil.which(spec.command) or Path(spec.command).is_file())
    return shutil.which(spec.command) is not None


def _clean_env(spec: RunnerSpec, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for pattern in spec.env_drop:
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            for k in list(env):
                if k.startswith(prefix):
                    env.pop(k, None)
        else:
            env.pop(pattern, None)
    if extra_env:
        env.update(extra_env)
    return env


def run_agent(
    spec: RunnerSpec,
    model: str,
    prompt: str,
    cwd: Path,
    *,
    readonly: bool = False,
    timeout_s: int = 1800,
    extra_env: dict[str, str] | None = None,
) -> RunResult:
    """Execute one agent step cleanly with a prompt and timeout."""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="harness-prompt-") as tmp:
        prompt_file = Path(tmp) / "prompt.md"
        prompt_file.write_text(prompt, encoding="utf-8", newline="\n")
        argv, use_stdin = build_argv(spec, model, readonly, prompt_file)
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                input=prompt if use_stdin else None,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=timeout_s,
                env=_clean_env(spec, extra_env),
            )
            dur = round(time.monotonic() - t0, 2)
            text, cost = parse_runner_output(spec.kind, proc.stdout)
            return RunResult(
                ok=proc.returncode == 0,
                exit_code=proc.returncode,
                stdout=text,
                stderr=proc.stderr,
                duration_s=dur,
                runner=spec.name,
                model=model,
                cost_usd=cost,
            )
        except subprocess.TimeoutExpired as exc:
            dur = round(time.monotonic() - t0, 2)
            return RunResult(
                ok=False,
                exit_code=124,
                stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
                stderr=f"Timed out after {timeout_s}s",
                duration_s=dur,
                runner=spec.name,
                model=model,
                timed_out=True,
            )
        except OSError as exc:
            dur = round(time.monotonic() - t0, 2)
            return RunResult(
                ok=False,
                exit_code=127,
                stdout="",
                stderr=f"Failed to launch runner {spec.name!r} ({spec.command}): {exc}",
                duration_s=dur,
                runner=spec.name,
                model=model,
            )
