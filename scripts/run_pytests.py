#!/usr/bin/env python3
"""Run unittest suites in parallel across processes for fast `make test-unit` feedback.

Usage: run_pytests.py [--classes] [ROOT]

Default: one unit per `test_*.py` module in ROOT (explainer-video).
--classes: one unit per `module.TestClass` (narrate-mcp: its slow tests are in a few large
modules, so module-level units leave one long pole). Units are discovered with unittest's
loader in this process, so run it with the interpreter that has the suite's dependencies
(e.g. `uv run --project ...`); each unit then runs in a subprocess of that same interpreter.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def units_by_module(root: Path) -> list[str]:
    return sorted(p.stem for p in root.glob("test_*.py"))


def units_by_class(root: Path) -> list[str]:
    suite = unittest.TestLoader().discover(str(root), pattern="test_*.py", top_level_dir=str(root))
    units: set[str] = set()

    def walk(s):
        for t in s:
            if isinstance(t, unittest.TestSuite):
                walk(t)
            else:
                # ids look like "test_adopt.Adoption.test_x": keep "test_adopt.Adoption"
                units.add(".".join(t.id().split(".")[:2]))

    walk(suite)
    return sorted(units)


def main() -> int:
    args = sys.argv[1:]
    by_class = "--classes" in args
    args = [a for a in args if a != "--classes"]
    root = Path(args[0] if args else ".").resolve()
    units = units_by_class(root) if by_class else units_by_module(root)
    if not units:
        sys.exit(f"no test_*.py modules found in {root}")
    workers = max(1, min(int(os.environ.get("PYTEST_JOBS", "6")), len(units)))

    def run(unit: str):
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, "-m", "unittest", unit], cwd=root, capture_output=True, text=True)
        return unit, r.returncode, time.monotonic() - t0, r.stdout, r.stderr

    t_all = time.monotonic()
    with ThreadPoolExecutor(workers) as ex:
        results = list(ex.map(run, units))
    wall = time.monotonic() - t_all
    bad = [r for r in results if r[1] != 0]
    for unit, rc, dt, out, err in bad:
        sys.stderr.write(f"\n=== FAIL {unit} (rc={rc}, {dt:.2f}s) ===\n{out}{err}")
    total_tests = 0
    for _, _, _, _, err in results:
        for line in err.splitlines():
            if line.startswith("Ran ") and " test" in line:
                try:
                    total_tests += int(line.split()[1])
                except ValueError:
                    pass
    kind = "classes" if by_class else "modules"
    if bad:
        print(f"python unit tests FAILED: {len(bad)}/{len(units)} {kind} failed in {wall:.2f}s", file=sys.stderr)
        return 1
    print(f"Ran {total_tests} tests across {len(units)} {kind} in {wall:.2f}s (parallel={workers}) OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
