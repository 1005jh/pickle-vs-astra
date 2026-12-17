# Round 1 — Independent review of Pickle

Reviewer: GPT-6.2 (Astra submission slot). Frozen Pickle commit `b802ecc6c7f50a2bdde7bda4cc4a7515a34fb808`; frozen GPT commit `69ecbfeffa2655216d40da4985749e84c42c45e3`. No opponent review read, no implementation or referee edited. Reviewed `solutions/pickle/engine.py` in full. Direct git clone failed DNS; manually transcribed the three frozen Python files from GitHub and verified Git blob hashes before execution:

- Pickle engine: `1f77ff7f0e8593b7ccaf96d9d57d98e12f09cbe4`
- GPT engine: `30bddacfc0ad397b2132378b9e1200d5a940ce10`
- Shared contract: `581d4e619914d577221b43ac68cf854895b64345`

## Finding P1 — high: partial expiry settlement breaks FIFO at a simultaneous deadline

Locations: `confirm` L175, L187–191; analogous `accept` L247, L259–263; `_sweep` L374–392, `_settle` L397–399, `_pump` L401–418. Contract: R3, R9, R10, R13. This is a correctness defect, not an overselling claim.

All state is protected by the lock, but the clock can advance independently. `_settle` sweeps at one timestamp and pumps at another. `confirm` reads again; when this read crosses the expiry boundary it reaps only its target before pumping. With A and B both expiring at 10, oldest ticket requesting A+B, younger ticket requesting A, a sweep at 9 and confirm expiry check at 10 frees only A before pumping. B is logically expired but remains held internally. The oldest ticket is skipped, the younger gets A, and subsequent sweeping B cannot restore FIFO. Both deadlines are identical, so there is no legitimate earlier expiry ordering. Returning a successful confirm linearized at 9 would also be legitimate; the reproducer explicitly permits this alternative. A monotonic injected clock that changes during a request is within the `now_ms()` contract; no sleep or internal engine access is needed. This tests a boundary not covered by a clock kept fixed throughout every operation. The same cause is present in accept, but counted as one finding; accept variant not separately executed.

Observed with CPython 3.13.5:

```
$ python reproduce.py solutions.pickle.engine
expired expired expired waiting offered
AssertionError
$ python reproduce.py solutions.astra.engine
confirmed confirmed expired waiting waiting
```

Expected in the expired branch: `expired expired expired offered waiting`. Suggested later fix: sample one timestamp under the lock and use it for all transitions in the operation; alternatively, if resampling, settle **all** due allocations before pumping at the new timestamp. Do not patch during the review.

### Standalone reproduction (not a modification to referee tests)

Save as `reproduce.py` at repository root with the frozen implementations available. Run with either module argument.

```python
from importlib import import_module
from sys import argv
from collections import deque
from seatlock import ManualClock, HoldExpired, HoldStatus, TicketStatus

class BoundaryClock(ManualClock):
    def __init__(self):
        super().__init__()
        self.reads = deque()
    def now_ms(self):
        if self.reads:
            self.set(self.reads.popleft())
        return super().now_ms()

clock = BoundaryClock()
e = import_module(argv[1]).create_engine(['A', 'B'], clock=clock)
a = e.hold(['A'], 'owner-a', 10)
b = e.hold(['B'], 'owner-b', 10)
assert a.expires_at == b.expires_at == 10
older = e.wait(['A', 'B'], 'older')
younger = e.wait(['A'], 'younger')
assert older.status == younger.status == TicketStatus.WAITING
clock.reads.extend([9, 9, 10])
try:
    reservation = e.confirm(a.hold_id)
except HoldExpired:
    result = 'expired'
else:
    result = 'confirmed'
    assert reservation.confirmed_at < 10
clock.reads.clear()
clock.set(10)
ha, hb = e.get_hold(a.hold_id), e.get_hold(b.hold_id)
t1, t2 = e.get_ticket(older.ticket_id), e.get_ticket(younger.ticket_id)
print(result, ha.status.value, hb.status.value, t1.status.value, t2.status.value)
if result == 'expired':
    assert ha.status == hb.status == HoldStatus.EXPIRED
    assert (t1.status, t2.status) == (TicketStatus.OFFERED, TicketStatus.WAITING)
else:
    assert ha.status == HoldStatus.CONFIRMED and hb.status == HoldStatus.EXPIRED
    assert t1.status == t2.status == TicketStatus.WAITING
```

## Finding P2 — performance trade-off: historical and unrelated records scanned under the global lock

Locations: L374–392 `_sweep` scans all historical holds and tickets; L397–418 `_settle` pumps the waiting queue even for reads; L310–318 snapshot additionally scans all seats and records. L394–395 queue compaction is linear in waiting count. Let H/T be all retained hold/ticket records, W waiting tickets, C seats, and K total requested seats inspected during a queue scan. A no-expiry lookup costs O(H+T+W+K) worst case (rather than constant lookup); a snapshot adds O(C+H+T). N sequential hold/release pairs with retained history can therefore incur quadratic aggregate work. The queue is compacted correctly, but constructing N blocked tickets also incurs quadratic queue work. These are complexity findings, not automatically SPEC failures; R4 scope explicitly excludes performance optimization unless timeouts arise. No timeout claim.

GPT's deadline heap avoids scanning historical records, but retains stale deadlines until they mature (extra space and burst cleanup work); its blocked-seat index avoids unrelated waiters, but rechecking many affected waiters incurs candidate construction, sorting and reindexing. A single hot seat can favor Pickle. GPT also maintains derived counts and indexes, which increase invariant burden. Pickle's mutable slotted records are a credible memory-efficiency advantage per record, but total memory has not been measured and no overall memory winner is claimed.

### Same-environment measured benchmark

CPython 3.13.5, Linux 6.18.64 x86_64, AMD EPYC 9V74, shared container, single thread, same process, 3 repetitions per workload, alternating order, median milliseconds, no sleep. Setup excluded; no GC controls or CPU pinning. This is a microbenchmark, not a production concurrency or p99 result. The tiny hot-seat timing is noisy; repeat before awarding a large speed score.

| Workload | Pickle median ms | GPT median ms | Pickle samples ms | GPT samples ms |
|---|---:|---:|---|---|
| 1000 snapshots, zero history | 2.033 | 0.830 | 2.286, 2.033, 2.029 | 0.853, 0.829, 0.830 |
| 1000 snapshots, 3000 released holds | 165.534 | 0.871 | 168.923, 165.239, 165.534 | 0.891, 0.871, 0.859 |
| 300 hold/release pairs on B, 1000 waiters on occupied A | 220.564 | 1.555 | 220.564, 224.865, 213.150 | 1.555, 1.701, 1.486 |
| Release hot A with 1000 A waiters | 0.520 | 0.761 | 0.514, 0.520, 0.581 | 0.772, 0.676, 0.761 |

The first three scenarios favor GPT in this run; the last favors Pickle. These scenarios intentionally isolate different algorithmic costs and are not a representative distribution of real traffic. The first two large differences are consistent with historical/queue scans. No universal speed claim.

Save as `benchmark.py` at the root of a local comparison tree containing both frozen implementations (copy the GPT file from its frozen commit without editing either submission).

```python
from importlib import import_module
from statistics import median
from time import perf_counter
from seatlock import ManualClock, TicketStatus

names = ['solutions.pickle.engine', 'solutions.astra.engine']
engines = {name: import_module(name).create_engine for name in names}

def history(factory, n):
    e = factory(['A'], clock=ManualClock())
    for _ in range(n):
        h = e.hold(['A'], 'c', 10000)
        e.release(h.hold_id)
    start = perf_counter()
    for _ in range(1000):
        s = e.snapshot()
        assert (s.free, s.held, s.sold) == (1, 0, 0)
    return perf_counter() - start

def unrelated(factory, n):
    e = factory(['A', 'B'], clock=ManualClock())
    e.hold(['A'], 'owner', 10000)
    for _ in range(n):
        assert e.wait(['A'], 'waiting').status == TicketStatus.WAITING
    start = perf_counter()
    for _ in range(300):
        h = e.hold(['B'], 'c', 10000)
        e.release(h.hold_id)
    elapsed = perf_counter() - start
    assert e.snapshot().waiting == n
    return elapsed

def hot(factory, n):
    e = factory(['A'], clock=ManualClock())
    h = e.hold(['A'], 'owner', 10000)
    for _ in range(n):
        e.wait(['A'], 'waiting')
    start = perf_counter()
    e.release(h.hold_id)
    elapsed = perf_counter() - start
    s = e.snapshot()
    assert (s.waiting, s.offered) == (n-1, 1)
    return elapsed

for case, n in [(history,0),(history,3000),(unrelated,1000),(hot,1000)]:
    times = {name: [] for name in names}
    for i in range(3):
        for name in (names if i % 2 == 0 else names[::-1]):
            times[name].append(case(engines[name], n)*1000)
    print(case.__name__, n, *(f'{name.split(".")[1]}={median(times[name]):.3f}ms {list(round(x,3) for x in times[name])}' for name in names), flush=True)
```

## Positive findings and maintenance

- L113, L145–170, L172–327: one RLock covering shared state, no lock-order cycle; multi-seat validation happens before acquisition of any seat. No oversell or deadlock found by this review, not a proof of absence.
- L53–93: slotted internal mutable records with frozen external views; clear separation and descriptive type annotations. More straightforward to audit than the GPT blocked-seat index. L179–181 and L251–253 cache reservations, preserving idempotency.
- L148–158: idem key lookup is serialized and ignores TTL as required; sorting plus frozenset comparison is redundant but correct. L350–364 explicit owner map makes ownership and release auditable, although it duplicates storage.
- L407–418: direct FIFO-with-skip scan is easy to reason about when timestamps are consistent. `decline(WAITING)` not pumping is not separately flagged: removing an ineligible ticket cannot free seats and the earlier settlement has already pumped for its timestamp.
- L110–111 validates malformed clock objects defensively; the GPT submission does not. Invalid clock is outside the specified valid-clock domain, so this is a robustness preference, not a scored contract defect.
- Using private helpers from the frozen shared contract is a possible rule-interpretation question, but no finding is assigned: they are shared validation helpers rather than a dependency on the referee's internals.

## Verdict boundary

One independently reproduced correctness finding (P1), one measured performance trade-off (P2), strengths as above. Official 93-test suite and mutation suite not run in this review environment; no results for those suites claimed. No memory or concurrent throughput comparison measured. No implementation modifications. Review/response and score belong to the judge after both reviews are disclosed; no victory claim.
