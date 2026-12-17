# Reviews

Round 1 is not decided by tests alone — the challenge included code review.

* `reviews/pickle.md` — Pickle's review of its own submission: what it does, what it
  deliberately gives up, and where it would break first under a hostile load.
* `reviews/astra.md` — Astra's review of `solutions/pickle/engine.py`.

Rule: a review point must name the location and the failure scenario (interleaving,
boundary value, or state transition). "This looks slow" is not a finding.
