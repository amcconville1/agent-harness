"""Vendor-neutral tier routing: alternating pools, quota failover, and cooldown memory."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading
from zoneinfo import ZoneInfo

from .config import HarnessConfig, TierTarget
from .runners import RunResult, run_agent
from .tasks import _atomic_write, log_event

COOLDOWNS_FILE = "cooldowns.json"
_LOCK = threading.Lock()
_QUOTA_RE = re.compile(
    r"hit your (?:\d+-hour )?limit|usage limit|rate[_ -]?limit|too many requests|\b429\b|resource_exhausted"
    r"|quota(?:\s+(?:exceeded|exhausted|limit))|insufficient_quota|overloaded_error|credit balance is too low|out of (?:extra )?usage",
    re.IGNORECASE,
)
_WALL_RE = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)(?:\s*\(([^)]+)\))?", re.IGNORECASE)
_REL_RE = re.compile(r"\bin\s+(\d+)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", re.IGNORECASE)
_ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\b")

def _utc(dt: datetime | None = None) -> datetime:
    v = dt if dt is not None else datetime.now(timezone.utc)
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)

def _iso(dt: datetime) -> str:
    return _utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")

def is_quota_error(res: RunResult) -> bool:
    """True only when a failed runner call matches high-signal quota/rate-limit patterns."""
    if res.ok or res.timed_out or res.exit_code == 127:
        return False
    return bool(_QUOTA_RE.search((res.stderr or "")[-1000:] + "\n" + (res.stdout or "")[-1000:]))

def parse_reset_until(text: str, *, now: datetime | None = None, default_s: int = 1800) -> datetime:
    """Parse a UTC-aware reset timestamp from quota output, clamped to [60s, 24h]."""
    base, msg = _utc(now), text or ""
    lo, hi = base + timedelta(seconds=60), base + timedelta(seconds=86400)
    target: datetime | None = None
    if (m := _WALL_RE.search(msg)) and 1 <= int(m.group(1)) <= 12 and 0 <= int(m.group(2) or 0) <= 59:
        h24 = (int(m.group(1)) % 12) + (12 if m.group(3).lower() == "pm" else 0)
        tz_name = (m.group(4) or "").strip()
        try:
            tz = timezone.utc if tz_name.upper() in ("UTC", "Z", "GMT") else (ZoneInfo(tz_name) if tz_name else None)
        except Exception:
            tz = None
        local_now = base.astimezone(tz or base.astimezone().tzinfo or timezone.utc)
        cand = local_now.replace(hour=h24, minute=int(m.group(2) or 0), second=0, microsecond=0)
        target = (cand + timedelta(days=1) if cand <= local_now else cand).astimezone(timezone.utc)
    if target is None and (m := _REL_RE.search(msg)):
        target = base + timedelta(seconds=int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2).lower()[0]])
    if target is None and (m := _ISO_RE.search(msg)):
        try:
            target = _utc(datetime.fromisoformat(m.group(1)))
        except ValueError:
            target = None
    return base + timedelta(seconds=default_s) if target is None else max(lo, min(hi, target))

def _read_active(path: Path, base: datetime) -> tuple[dict[str, datetime], bool]:
    if not path.is_file():
        return {}, False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = None
    if not isinstance(raw, dict):
        return {}, True
    active: dict[str, datetime] = {}
    for k, v in raw.items():
        try:
            if isinstance(k, str) and isinstance(v, str) and (dt := _utc(datetime.fromisoformat(v))) > base:
                active[k] = dt
        except ValueError:
            pass
    return active, len(active) != len(raw)

def load_cooldowns(state_dir: Path, *, now: datetime | None = None) -> dict[str, datetime]:
    with _LOCK:
        return _read_active(state_dir / COOLDOWNS_FILE, _utc(now))[0]

def record_cooldown(state_dir: Path, runner: str, model: str, until: datetime, *, now: datetime | None = None) -> datetime:
    base, until_utc, path = _utc(now), _utc(until), state_dir / COOLDOWNS_FILE
    with _LOCK:
        data, _ = _read_active(path, base)
        data[f"{runner}:{model}"] = until_utc
        _atomic_write(path, json.dumps({k: _iso(v) for k, v in sorted(data.items())}, indent=2) + "\n")
    return until_utc

def clear_cooldown(state_dir: Path, runner: str, model: str, *, now: datetime | None = None) -> None:
    path = state_dir / COOLDOWNS_FILE
    with _LOCK:
        if not path.is_file():
            return
        data, dirty = _read_active(path, _utc(now))
        if data.pop(f"{runner}:{model}", None) is not None or dirty:
            _atomic_write(path, json.dumps({k: _iso(v) for k, v in sorted(data.items())}, indent=2) + "\n")

def ordered_candidates(tier: TierTarget, *, task_id: str = "", exclude: tuple[str, str] | None = None) -> list[TierTarget]:
    cands = list(tier.candidates)
    if tier.strategy == "alternate" and task_id and len(cands) > 1:
        m = re.search(r"\d+", task_id)
        offset = ((int(m.group(0)) - 1) if m else sum(ord(ch) for ch in task_id)) % len(cands)
        cands = cands[offset:] + cands[:offset]
    return [c for c in cands if (c.runner, c.model) != exclude] if exclude else cands

def run_tier(
    cfg: HarnessConfig, tier: TierTarget, prompt: str, cwd: Path, *,
    readonly: bool = False, task_id: str = "", exclude: tuple[str, str] | None = None,
    invoke: Callable[..., RunResult] = run_agent,
) -> RunResult:
    """Run a tier with cooldown-aware selection and automatic failover on quota errors."""
    eligible = ordered_candidates(tier, task_id=task_id, exclude=exclude)
    if not eligible:
        return RunResult(False, 1, "", "No distinct runner/model candidate available for tier.", 0.0, tier.runner, tier.model)
    cds = load_cooldowns(cfg.state_path)
    active = [c for c in eligible if f"{c.runner}:{c.model}" not in cds] or [min(eligible, key=lambda c: cds[f"{c.runner}:{c.model}"])]
    total_cost: float | None = None
    for i, cand in enumerate(active):
        res = invoke(cfg.runners[cand.runner], cand.model, prompt, cwd, readonly=readonly, timeout_s=cfg.agent_timeout_s, extra_env=cfg.loop_env)
        if res.cost_usd is not None:
            total_cost = (total_cost or 0.0) + res.cost_usd
        out = replace(res, cost_usd=total_cost) if total_cost != res.cost_usd else res
        if res.ok:
            clear_cooldown(cfg.state_path, cand.runner, cand.model)
        if res.ok or not is_quota_error(res):
            return out
        until = parse_reset_until((res.stderr or "")[-1000:] + "\n" + (res.stdout or "")[-1000:])
        record_cooldown(cfg.state_path, cand.runner, cand.model, until)
        if i + 1 < len(active):
            nxt = active[i + 1]
            log_event(cfg.state_path, "runner.fallback", task=task_id, from_runner=cand.runner, from_model=cand.model, to_runner=nxt.runner, to_model=nxt.model, cooldown_until=_iso(until), reason="quota")
    return out
