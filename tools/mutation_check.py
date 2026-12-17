"""Referee self-check: does the suite actually catch broken engines?

Each mutant below is a small, plausible bug. A referee suite that passes every
mutant proves nothing; run this after touching the tests.

    python3 tools/mutation_check.py
"""

from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (module, one-line description, must_be_caught)
MUTANTS = [
    ("tools.mutants.never_expire", "holds are only expired on explicit access (lazy sweep skipped)", True),
    ("tools.mutants.partial_hold", "multi-seat hold takes seats one by one and leaks on conflict", True),
    ("tools.mutants.no_idempotency", "idempotency key ignored entirely", True),
    ("tools.mutants.unaccounted_offers", "snapshot counts only holds, not waitlist offers", True),
    ("tools.mutants.no_lock", "no mutual exclusion at all (GIL-dependent)", True),
]


def run(impl: str):
    env = dict(os.environ, SEATLOCK_IMPL=impl, PYTHONPATH=ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    tail = (proc.stderr or proc.stdout).strip().splitlines()
    detail = tail[-1] if tail else ""
    return proc.returncode, detail


def main() -> int:
    print(f"{'mutant':<34} {'result':<28} verdict")
    print("-" * 96)
    problems = 0
    for impl, description, must_fail in MUTANTS:
        code, detail = run(impl)
        caught = code != 0
        if must_fail:
            verdict = "caught (good)" if caught else "MISSED -> suite too weak"
            problems += 0 if caught else 1
        else:
            verdict = "caught" if caught else "survived (racy, acceptable)"
        print(f"{impl.split('.')[-1]:<34} {detail[:26]:<28} {verdict}")
        print(f"    {description}")
    print("-" * 96)
    if problems:
        print(f"{problems} mutant(s) survived that must be caught.")
        return 1
    print("All mandatory mutants were caught.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
