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

# (module, requirement it attacks, one-line description, must_be_caught)
MUTANTS = [
    # -- Round 1 contract ------------------------------------------------------
    ("tools.mutants.never_expire", "R3/R10", "holds are only expired on explicit access (lazy sweep skipped)", True),
    ("tools.mutants.partial_hold", "R2", "multi-seat hold takes seats one by one and leaks on conflict", True),
    ("tools.mutants.no_idempotency", "R6", "idempotency key ignored entirely", True),
    ("tools.mutants.unaccounted_offers", "R7", "snapshot counts only holds, not waitlist offers", True),
    ("tools.mutants.no_lock", "R14", "no mutual exclusion at all (GIL-dependent)", True),
    # -- Round 2 contract ------------------------------------------------------
    ("tools.mutants.multi_stamp", "R15", "one call settles at one clock reading and acts at another", True),
    ("tools.mutants.priority_ignored", "R16", "priority accepted, validated, then queued FIFO anyway", True),
    ("tools.mutants.sampled_snapshot", "R17", "snapshot counts a sample of records; the sum still balances", True),
    ("tools.mutants.linear_settle", "R17", "correct engine, but every call scans all history", True),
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
    print(f"{'mutant':<22} {'req':<8} {'result':<20} verdict")
    print("-" * 96)
    problems = 0
    for impl, requirement, description, must_fail in MUTANTS:
        code, detail = run(impl)
        caught = code != 0
        if must_fail:
            verdict = "caught (good)" if caught else "MISSED -> suite too weak"
            problems += 0 if caught else 1
        else:
            verdict = "caught" if caught else "survived (racy, acceptable)"
        print(f"{impl.split('.')[-1]:<22} {requirement:<8} {detail[:18]:<20} {verdict}")
        print(f"    {description}")
    print("-" * 96)
    if problems:
        print(f"{problems} mutant(s) survived that must be caught.")
        return 1
    print("All mandatory mutants were caught.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
