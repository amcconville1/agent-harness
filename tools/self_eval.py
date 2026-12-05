"""Deterministic anti-bloat self-eval probe for agent-harness dogfooding."""

from __future__ import annotations

from dataclasses import fields
import json
import os
from pathlib import Path
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.config import HarnessConfig  # noqa: E402


def main() -> int:
    out_env = os.environ.get("HARNESS_EVAL_OUT")
    if not out_env:
        print("HARNESS_EVAL_OUT is not set", file=sys.stderr)
        return 2

    py_files = sorted((ROOT / "harness").glob("*.py"))
    counts = {p.name: len(p.read_text(encoding="utf-8").splitlines()) for p in py_files}
    total_loc = sum(counts.values())
    max_mod = max(counts.values()) if counts else 0
    knob_count = len(fields(HarnessConfig))

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ext_deps = len(pyproject.get("project", {}).get("dependencies", []))

    payload = {
        "schema": 1,
        "suite": "self-probe",
        "valid": True,
        "sample_size": 1,
        "metrics": {
            "total_py_loc": float(total_loc),
            "max_module_loc": float(max_mod),
            "config_knob_count": float(knob_count),
            "external_deps": float(ext_deps),
        },
        "notes": [f"modules={len(counts)} largest={max(counts, key=counts.get) if counts else 'none'}({max_mod})"],
    }
    Path(out_env).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
