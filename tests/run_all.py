"""Run every tests/**/test_*.py in its own process and report a summary.

    ./.venv/bin/python tests/run_all.py

Each test file is self-contained (no pytest): it sets its own temp ATTRIBUTION_DB_PATH
and exits non-zero on failure. We run them isolated so one file's env/DB can't leak
into another, and roll the exit codes up into one PASS/FAIL.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent


def main() -> int:
    files = sorted(p for p in TESTS_DIR.rglob("test_*.py"))
    if not files:
        print("no test files found")
        return 1

    results: list[tuple[str, bool]] = []
    for f in files:
        rel = f.relative_to(ROOT)
        print(f"\n{'=' * 70}\nRUN  {rel}\n{'=' * 70}")
        proc = subprocess.run([sys.executable, str(f)], cwd=str(ROOT))
        results.append((str(rel), proc.returncode == 0))

    passed = sum(1 for _, ok in results if ok)
    print(f"\n{'#' * 70}\nSUITE SUMMARY: {passed}/{len(results)} files passed\n{'#' * 70}")
    for rel, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {rel}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
