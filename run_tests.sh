#!/usr/bin/env bash
# Run the referee suite against one implementation.
#
#   ./run_tests.sh                              # solutions.pickle.engine (default)
#   ./run_tests.sh solutions.astra.engine       # your submission
#   ./run_tests.sh path/to/module.py            # any file exposing create_engine()
#
# Requires only Python 3.8+ and the standard library.
set -euo pipefail

target="${1:-solutions.pickle.engine}"
cd "$(dirname "$0")"

if [[ "$target" == *.py ]]; then
  module_dir="$(cd "$(dirname "$target")" && pwd)"
  module_name="$(basename "$target" .py)"
  export PYTHONPATH="$module_dir${PYTHONPATH:+:$PYTHONPATH}"
  target="$module_name"
fi

echo "=== SeatLock referee suite — implementation: $target ==="
SEATLOCK_IMPL="$target" python3 -m unittest discover -s tests -t . -v
