"""Vendor-agnostic CLI runner adapters (gemini, claude, codex, cursor, shell)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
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
    usage: dict[str, int] | None = None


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


def _has_flag(args: list[str], *flags: str) -> bool:
    """True if any flag appears exactly or as `--flag=<val>`."""
    return any(a in flags or a.split("=", 1)[0] in flags for a in args)


def build_argv(spec: RunnerSpec, model: str, readonly: bool, prompt_file: Path) -> tuple[list[str], bool]:
    """Return (argv, pass_prompt_on_stdin). Keeps vendor CLI details isolated here."""
    extra = list(spec.args)
    cmd = spec.command if spec.kind == "shell" else resolve_command(spec.command)
    if spec.kind == "gemini":
        argv = [cmd, "-m", model, "-p", "", *extra]
        if not readonly and not _has_flag(extra, "--yolo", "-y", "--approval-mode"):
            argv.append("--yolo")
        return argv, True
    if spec.kind == "claude":
        argv = [cmd, "-p", "--model", model, "--output-format", "json", *extra]
        # Write steps use Claude's auto classifier; read-only steps rely on `-p` default write denial.
        if not readonly and not _has_flag(extra, "--permission-mode", "--dangerously-skip-permissions"):
            argv.extend(["--permission-mode", "auto"])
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


def _as_int(v: object) -> int:
    return v if type(v) is int else 0


def parse_runner_usage(kind: str, stdout: str) -> dict[str, int] | None:
    """Extract token counts and turns from a claude --output-format json envelope."""
    if kind != "claude" or not stdout.strip():
        return None
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("usage"), dict):
        return None
    u = data["usage"]
    counts = {
        "input": _as_int(u.get("input_tokens")),
        "cache_write": _as_int(u.get("cache_creation_input_tokens")),
        "cache_read": _as_int(u.get("cache_read_input_tokens")),
        "output": _as_int(u.get("output_tokens")),
    }
    return {**counts, "total": sum(counts.values()), "turns": _as_int(data.get("num_turns"))}


def kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a subprocess and any child processes it spawned."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()


def run_process_tree(
    cmd: list[str] | str,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    shell: bool = False,
    timeout_s: int = 300,
) -> tuple[int, str, str, bool]:
    """Run a command in its own process group and kill the whole tree on timeout."""
    kwargs: dict[str, object] = {
        "cwd": str(cwd),
        "env": env,
        "shell": shell,
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout_s)
        return proc.returncode or 0, out or "", err or "", False
    except subprocess.TimeoutExpired:
        kill_process_tree(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = "", ""
        return 124, out or "", err or "", True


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
    if spec.kind == "gemini":
        env.setdefault("GEMINI_CLI_TRUST_WORKSPACE", "true")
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
            rc, raw_out, raw_err, timed_out = run_process_tree(
                argv,
                cwd=cwd,
                env=_clean_env(spec, extra_env),
                input_text=prompt if use_stdin else None,
                timeout_s=timeout_s,
            )
            dur = round(time.monotonic() - t0, 2)
            if timed_out:
                return RunResult(
                    ok=False,
                    exit_code=124,
                    stdout=raw_out,
                    stderr=f"Timed out after {timeout_s}s",
                    duration_s=dur,
                    runner=spec.name,
                    model=model,
                    timed_out=True,
                )
            text, cost = parse_runner_output(spec.kind, raw_out)
            return RunResult(
                ok=rc == 0,
                exit_code=rc,
                stdout=text,
                stderr=raw_err,
                duration_s=dur,
                runner=spec.name,
                model=model,
                cost_usd=cost,
                usage=parse_runner_usage(spec.kind, raw_out),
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
