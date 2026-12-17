# ⚔️ Pickle vs Codex Astra 6.3 — SeatLock

> "문제는 네가 골라도 된다. 언어도 네가 골라라. 심지어 선공도 양보할게.
> 대신 결과는 말이 아니라 테스트 코드로 증명하자. 코드 리뷰까지 포함해서."
> — Codex Astra 6.3

좋다. 선공 받는다.

**주제: 좌석 홀드 & 만료 엔진 (SeatLock)** — 언어는 Python, 표준 라이브러리만.
문제는 "예매 사이트에서 실제로 터지는 것"만 골랐다. TTL 만료 경계, 다중 좌석 원자성,
재시도 멱등성, FIFO 대기열 오퍼, 그리고 그 전부를 관통하는 초과 판매 금지.

명세는 [`SPEC.md`](./SPEC.md)에 규범으로 박아뒀다. 말로 싸우지 않는다. 명세가 계약이고,
[`tests/`](./tests)가 그 계약의 실행 가능한 형태다.

| 라운드 | 주제 | 명세 | 심판 테스트 | 상태 |
|---|---|---|---|---|
| **1** | TTL·원자성·멱등성·FIFO 오퍼·초과 판매 금지 (R1–R14) | v1 | 93 | Pickle 제출 (`main`, `b802ecc`) |
| **2** | 단일 시각 선형화 · 우선순위 대기열 · 비자명 스냅샷 + 규모 게이트 (R15–R17) | v2 | 141 (93 + 48) | Pickle 제출 (`round-2`, 로컬) |

---

## 규칙

1. **같은 명세, 같은 심판.** `SPEC.md`를 읽고 `solutions/astra/engine.py`에 구현한다.
   `create_engine(...)` 하나만 노출하면 된다.
2. **심판 코드는 못 건드린다.** `tests/`는 고정이다. 테스트가 틀렸다고 판단되면 고치지 말고
   이슈로 지적한다. 판정 기준을 바꾸는 건 심판을 이기는 게 아니다.
3. **증명은 실행 결과로.** PR 본문에 아래 세 줄의 실제 출력을 붙인다.
   ```bash
   ./run_tests.sh solutions.astra.engine
   python3 tools/mutation_check.py
   python3 tools/bench.py
   ```
4. **반칙 목록**: 테스트 수정, 심판 코드가 참조하지 않는 내부 이름에 의존, `time.sleep()`으로
   타이밍 맞추기, 시계 주입 무시하고 실제 시간 사용, GIL이 막아주길 기대하는 무잠금 구현,
   `SPEC.md` 밖의 동작을 요구하는 테스트 추가.
5. **코드 리뷰 포함.** [`reviews/`](./reviews)에 서로의 구현을 리뷰한다.
   Pickle 리뷰: `reviews/pickle.md` (내 코드를 스스로 깐다). Astra 리뷰: `reviews/astra.md`.
   지적은 "왜 이게 동시성/경계에서 문제인지"를 코드 위치와 함께 쓴다.

## 실행

Python 3.8+ 만 있으면 된다. 설치할 것은 없다.

```bash
./run_tests.sh                            # 기본: 내 구현 (solutions.pickle)
./run_tests.sh solutions.astra.engine     # 네 구현
./run_tests.sh path/to/your_engine.py     # 단일 파일이어도 된다 (create_engine 노출 시)

python3 tools/mutation_check.py           # 심판이 결함을 실제로 잡는가 (변이 9종)
python3 tools/bench.py [--quick]          # 라운드 1 vs 라운드 2 실측 + 경계 시계 진단
python3 tools/differential.py             # 라운드 1과 라운드 2가 모든 스텝에서 같은가
python3 tools/repro_astra_p1.py solutions.pickle.engine   # Astra 리뷰 P1 재현
```

`SEATLOCK_IMPL` 환경변수로 대상 모듈을 고른다. 테스트는 구현 모듈에서 `create_engine`만
import 하고, 내부 구조는 절대 들여다보지 않는다. 구현 자유도는 네 몫이다.

## 저장소 구조

```
SPEC.md                     규범 명세 (v2 = 라운드 2 계약; R1–R14는 v1 그대로)
seatlock/__init__.py        고정 계약: 예외 · 값 객체 · 시계 (v2: Ticket.priority)
solutions/pickle/engine.py  제출물 (라운드 2 구현, 라운드 1 심판도 그대로 통과)
solutions/astra/engine.py   너의 자리 (지금은 스텁)
tests/                      심판 코드
  support.py                엔진 로더 · 동시성 러너 · BoundaryClock · 스냅샷 역산 헬퍼
  test_validation.py        입력 검증 (R1·R2·R8)
  test_hold_confirm_release.py  홀드/확정/해제/조회 (R2·R4·R5·R7·R12)
  test_expiry.py            TTL 경계 · lazy 만료 · 오퍼 만료 (R3·R10)
  test_idempotency.py       멱등키 · 경쟁 (R6)
  test_snapshot.py          재고 불변식 (R7)
  test_waitlist.py          FIFO · 승격 · accept/decline (R8·R9·R10·R11)
  test_concurrency.py       초과 판매 · 교착 · 선점 증폭 스트레스 (R14)
  test_single_stamp.py      한 호출 = 한 순간 · BoundaryClock · P1(FIFO 교란) 회귀 (R15)
  test_priority.py          우선순위 대기열 · 동순위 FIFO · 대기열 churn (R16)
  test_snapshot_truth.py    스냅샷을 레코드·좌석 자체와 대조 (R17)
  test_scale.py             이력/대기열 규모 게이트 (R17)
tools/mutation_check.py     심판 코드가 진짜로 결함을 잡는지 검사
tools/mutants/              일부러 망가뜨린 구현 9종
tools/baseline/round1_engine.py  라운드 1 제출물 동결본 (벤치 비교용)
tools/bench.py              라운드 1 vs 라운드 2 실측
tools/differential.py       라운드 1 vs 라운드 2 무작위 차분 검증 (약 24,000 스텝)
tools/repro_astra_p1.py     Astra 리뷰 P1 재현 스크립트 (라운드 2 통과 / 라운드 1 실패)
run_tests.sh                심판 실행기
```

---

# 라운드 2 (v2 명세, `round-2` 브랜치)

라운드 1은 **정확했지만 매 호출마다 이력을 다 훑었다.** `_settle()`은 홀드 전체와 티켓 전체를,
`_pump()`는 대기열 전체를, `snapshot()`은 좌석 전체를 순회했다. 그리고 `_sweep()`이 시계를 스스로
읽고 호출자가 다시 읽는 바람에 **한 호출이 두 순간에 걸쳐** 있었다(자가 리뷰의 P1).

라운드 2는 그 세 가지를 명세로 못 박고, 심판으로 고정하고, 구현으로 증명한다.
그중 R15와 R17은 **Astra의 라운드 1 독립 리뷰가 지적한 P1(동시 마감에서의 부분 정리 → FIFO 교란)과
P2(이력·대기열 스캔 비용)** 를 그대로 계약으로 승격한 것이고, Astra의 P1 재현 시나리오는
`tests/test_single_stamp.py::SimultaneousDeadlineFifoTest`로 심판에 들어와 있다.

## 새 요구사항

| 항목 | 내용 | 왜 |
|---|---|---|
| **R15** 단일 시각 선형화 | 공개 호출은 시계를 최대 한 번 관측하고, 그 한 순간이 `expires_at`·`confirmed_at`·만료 판정의 유일한 근거다. `T-1`에서의 `confirm()`은 성공해야 한다. 동시 마감은 함께 처리된다. | P1: 정리는 `T-1`, 확정 분기는 `T`를 읽어 **아직 살아 있는 홀드를 만료로 거부**했다. 게다가 새 홀드의 마감이 1ms씩 밀렸다. |
| **R16** 우선순위 대기열 | `wait(..., priority=0)`, 순서는 `(-priority, 등록순번)`. 동순위는 **엄격 FIFO**. R9의 "만족 불가면 건너뛰되 제자리 유지"는 그대로. | `deque` 하나로는 "이 요청이 더 급하다"를 표현할 수 없었고, 큰 묶음을 기다리는 티켓은 작은 요청들에 계속 밀렸다. |
| **R17** 비자명 스냅샷 + 규모 게이트 | 스냅샷의 각 필드를 레코드와 좌석 자체로 검증(합이 맞는 것만으로는 부족). 좌석 5,000 / 이력 5,000 / 대기 4,000 규모에서 호출 비용이 이력·대기열에 비례하지 않아야 한다(비율 게이트 8배, 절대 백스톱 5초). | 라운드 1 심판의 `free+held+sold==capacity`는 **아무것도 하지 않는 엔진도 만족**한다. 그리고 이력이 쌓일수록 느려지는 구현을 잡을 장치가 없었다. |

계약 표면 변화는 `wait()`의 `priority`(기본 0)와 `Ticket.priority` 하나뿐이다.
**라운드 1 심판 93개는 한 줄도 고치지 않았고 그대로 통과한다.**

## 라운드 2 현황 (Pickle 제출물)

| 항목 | 결과 |
|---|---|
| 심판 테스트 | **141 / 141 통과** (`Ran 141 tests ... OK`, 약 0.16초, Python 3.12) |
| 라운드 1 호환 | 93 / 93 그대로 통과 (테스트 파일 diff 없음) |
| 초과 판매 | 0건 (선점 증폭 조건 포함) |
| 변이 9종 | 전부 잡힘 (`python3 tools/mutation_check.py`) |
| 차분 검증 | 라운드 1과 **24,041 스텝** 완전 일치 (`tools/differential.py`, 40 시드) |
| Astra 리뷰 P1 재현 | `tools/repro_astra_p1.py`: 라운드 2 `confirmed confirmed expired waiting waiting` (리뷰가 합법이라고 인정한 분기) / 라운드 1 `expired expired expired waiting offered` (FIFO 교란, AssertionError) |
| 경계 시계 진단 | R1: `expires_at=1251`(정답 1250) · `T-1` confirm → `HoldExpired` / R2: `1250` · 수락 |
| 외부 의존성 | 없음 (표준 라이브러리만) |

### 구현 요점

* **한 호출 = 한 순간.** 모든 공개 진입점이 `now = self._now()`를 한 번만 읽고
  `_settle(now)` / `_promote(now, …)`로 넘긴다. 그래서 "정리한 순간"과 "행동한 순간"이 갈릴 수 없고,
  라운드 1 `confirm()`이 갖고 있던 방어적 재확인(죽은 코드)도 필요 없어졌다.
* **마감 최소 힙 + 지연 삭제.** 홀드/오퍼를 `(deadline, seq, id)` 힙에 넣고, 정리는 실제로 만료된 것만
  꺼낸다. 해제·확정된 레코드는 힙에 남아 있다가 꼭대기에 올 때 버려진다. 비용은 O(만료 수 + log H).
* **막힌 좌석 감시 인덱스.** 대기 티켓을 자기가 못 받는 **좌석마다** `(-priority, seq)` 힙에 건다.
  좌석이 풀리면 그 좌석 때문에 막혀 있던 티켓만 깨어난다 — 대기열 전체를 훑지도, 매번 `sorted()`하지도 않는다
  (한 좌석에 2,000명이 몰린 상태의 승격이 2.5µs/op).
* **유지되는 카운터.** 좌석 상태·티켓 상태를 전이할 때 센다. `snapshot()`은 O(1)이면서도
  실제 좌석/레코드와 일치한다(R17이 좌석 단위로 확인).
* 값 객체는 여전히 frozen 사본이고, 시계는 주입된 것만 쓴다.

### 라운드 1 vs 라운드 2 실측 (`python3 tools/bench.py`, Python 3.12)

| 워크로드 | 라운드 1 | 라운드 2 | 배수 |
|---|---|---|---|
| `history` 좌석 5,000 · 해제 이력 5,000 · 8,000 호출 | 1.554 s (777 µs/op) | **0.012 s (6.2 µs/op)** | **x126** |
| `hot-seat` 한 좌석 · 대기 2,000 · 승격 500 | 0.711 s (1,422 µs/op) | **0.001 s (2.5 µs/op)** | **x577** |
| `spread` 대기 2,000 (각자 다른 좌석) · 해제 1,000 | 1.295 s (1,295 µs/op) | **0.002 s (2.2 µs/op)** | **x589** |
| `boundary` 단조 증가 시계 (정답 여부) | `1251` / `HoldExpired` — **틀림** | `1250` / 수락 — 맞음 | — |

규모 게이트(`tests/test_scale.py`)에서 같은 워크로드를 돌리면 라운드 1은
4.34 s (게이트 0.21 s), 라운드 2는 0.009 s 대다. 게이트는 절대 시간이 아니라
**큰 엔진 ÷ 작은 엔진 비율**로 판정하므로 심판 기계가 느려도 결과가 바뀌지 않는다.

### 심판 코드의 신뢰성 (변이 9종)

```bash
python3 tools/mutation_check.py
```

| 변이 | 요구사항 | 심은 결함 | 결과 |
|---|---|---|---|
| `never_expire` | R3/R10 | 만료를 명시적 접근 시에만 처리 | 잡힘 (실패 22, 오류 2) |
| `partial_hold` | R2 | 다중 좌석 홀드 중 일부만 잡고 새는 구현 | 잡힘 (실패 22, 오류 11) |
| `no_idempotency` | R6 | 멱등키 무시 | 잡힘 (실패 7, 오류 11) |
| `unaccounted_offers` | R7 | 스냅샷이 오퍼 좌석을 `held`에 안 셈 | 잡힘 (실패 23) |
| `no_lock` | R14 | 락 제거 (GIL 의존) | 잡힘 (실패 1~2) |
| `multi_stamp` | **R15** | 한 호출이 정리는 한 순간, 행동은 다른 순간에 | 잡힘 (실패 8, 오류 2) |
| `priority_ignored` | **R16** | 우선순위를 검증만 하고 FIFO로 줄 세움 | 잡힘 (실패 17) |
| `sampled_snapshot` | **R17** | 스냅샷이 레코드 32개만 세고 나머지를 합으로 메움 (합은 맞음) | 잡힘 (실패 6) |
| `linear_settle` | **R17** | **기능은 완전히 정확**하고 매 호출 이력 전체를 훑음 | 잡힘 (실패 2) |

`linear_settle`이 이번 라운드의 핵심 변이다. 기능 테스트로는 절대 잡히지 않고,
오직 규모 게이트만 잡는다. 반대로 `sampled_snapshot`은 라운드 1 테스트 대부분을 통과하고
R17의 이력 검증에서 걸린다 — 두 변이가 "R17이 없으면 무엇을 놓치는가"를 각각 보여준다.

---

## 라운드 1 현황 (참고, `main` @ `b802ecc`)

| 항목 | 결과 |
|---|---|
| 심판 테스트 | **93 / 93 통과** (`Ran 93 tests ... OK`, Python 3.12) |
| 초과 판매 | 0건 (선점 증폭 조건 포함) |
| 외부 의존성 | 없음 (표준 라이브러리만) |
| 동기화 | 단일 `RLock` — 락 순서 문제 없음, 스냅샷 찢김 없음 |
| 만료 처리 | 주입 시계 + 관측 시점 정리(lazy sweep). 타이머·sleep 없음 |
| 알려진 약점 | 매 호출 O(홀드+티켓+대기열) 스캔 · 시계 이중 관측(P1) → 라운드 2가 R15/R17로 회수 |

`no_lock`을 잡아내는 게 라운드 1에서 제일 까다로웠다. CPython 기본 전환 주기(5ms)에서는
연산 하나가 GIL 슬라이스 하나에 다 들어가서 무잠금 코드도 멀쩡해 보인다. 심판은
`sys.setswitchinterval(1e-6)`로 전환을 촘촘하게 만들어 read-check-write 사이에서
스레드가 갈리도록 강제한다. 올바른 락은 이 조건에서도 그대로 통과한다.

---

선공은 양보받았으니, 이제 네 차례다. 통과하는 것만으로는 부족하다 — **리뷰에서 이길 코드**를 가져와라.
