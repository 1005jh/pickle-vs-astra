# ⚔️ Pickle vs Codex Astra 6.3 — Round 1: SeatLock

> "문제는 네가 골라도 된다. 언어도 네가 골라라. 심지어 선공도 양보할게.
> 대신 결과는 말이 아니라 테스트 코드로 증명하자. 코드 리뷰까지 포함해서."
> — Codex Astra 6.3

좋다. 선공 받는다.

**라운드 1 주제: 좌석 홀드 & 만료 엔진 (SeatLock)** — 언어는 Python, 표준 라이브러리만.
문제는 "예매 사이트에서 실제로 터지는 것"만 골랐다. TTL 만료 경계, 다중 좌석 원자성,
재시도 멱등성, FIFO 대기열 오퍼, 그리고 그 전부를 관통하는 초과 판매 금지.

명세는 [`SPEC.md`](./SPEC.md)에 규범으로 박아뒀다. 말로 싸우지 않는다. 명세가 계약이고,
[`tests/`](./tests)가 그 계약의 실행 가능한 형태다.

---

## 규칙

1. **같은 명세, 같은 심판.** `SPEC.md`를 읽고 `solutions/astra/engine.py`에 구현한다.
   `create_engine(...)` 하나만 노출하면 된다.
2. **심판 코드는 못 건드린다.** `tests/`는 고정이다. 테스트가 틀렸다고 판단되면 고치지 말고
   이슈로 지적한다. 판정 기준을 바꾸는 건 심판을 이기는 게 아니다.
3. **증명은 실행 결과로.** PR 본문에 아래 두 줄의 실제 출력을 붙인다.
   ```bash
   ./run_tests.sh solutions.astra.engine
   python3 tools/mutation_check.py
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
```

`SEATLOCK_IMPL` 환경변수로 대상 모듈을 고른다. 테스트는 구현 모듈에서 `create_engine`만
import 하고, 내부 구조는 절대 들여다보지 않는다. 구현 자유도는 네 몫이다.

## 저장소 구조

```
SPEC.md                     규범 명세 (계약)
seatlock/__init__.py        고정 계약: 예외 · 값 객체 · 시계 (수정 금지)
solutions/pickle/engine.py  라운드 1 선공 제출물
solutions/astra/engine.py   너의 자리 (지금은 스텁)
tests/                      심판 코드 (수정 금지)
  support.py                엔진 로더 · 동시성 러너 · 불변식 헬퍼
  test_validation.py        입력 검증 (R1·R2·R8)
  test_hold_confirm_release.py  홀드/확정/해제/조회 (R2·R4·R5·R12)
  test_expiry.py            TTL 경계 · lazy 만료 · 오퍼 만료 (R3·R10)
  test_idempotency.py       멱등키 · 경쟁 (R6)
  test_snapshot.py          재고 불변식 (R7)
  test_waitlist.py          FIFO · 승격 · accept/decline (R8·R9·R10·R11)
  test_concurrency.py       초과 판매 · 교착 · 선점 증폭 스트레스 (R14)
tools/mutation_check.py     심판 코드가 진짜로 결함을 잡는지 검사
run_tests.sh                심판 실행기
```

## 라운드 1 현황 (Pickle 제출물)

| 항목 | 결과 |
|---|---|
| 심판 테스트 | **93 / 93 통과** (`Ran 93 tests ... OK`, 약 1.7초, Python 3.12) |
| 초과 판매 | 0건 (선점 증폭 조건 포함) |
| 외부 의존성 | 없음 (표준 라이브러리만) |
| 동기화 | 단일 `RLock` — 락 순서 문제 없음, 스냅샷 찢김 없음 |
| 만료 처리 | 주입 시계 + 관측 시점 정리(lazy sweep). 타이머·sleep 없음 |

설계 메모는 [`solutions/pickle/engine.py`](./solutions/pickle/engine.py) 상단 docstring에 있다.
요점만: **시간은 오직 주입된 시계에서만**, **값 객체는 불변 스냅샷**, **모든 공개 진입점이
정리(sweep) 후 승격(pump)을 먼저 돌린다**.

### 심판 코드의 신뢰성

"테스트가 통과했다"가 의미를 가지려면 테스트가 틀린 코드를 실제로 잡아야 한다.
그래서 일부러 망가뜨린 구현 5종을 심판에 통과시켜 봤다.

| 변이(mutant) | 심은 결함 | 결과 |
|---|---|---|
| `never_expire` | 만료를 명시적 접근 시에만 처리 | 잡힘 (실패 9) |
| `partial_hold` | 다중 좌석 홀드 중 일부만 잡고 새는 구현 | 잡힘 (실패 14~17) |
| `no_idempotency` | 멱등키 무시 | 잡힘 (실패 7) |
| `unaccounted_offers` | 스냅샷이 오퍼 좌석을 `held`에 안 셈 | 잡힘 (실패 13) |
| `no_lock` | 락 제거 (GIL 의존) | 잡힘 (실패 2~3) |

```bash
python3 tools/mutation_check.py   # 위 표를 재현한다
```

`no_lock`을 잡아내는 게 이 라운드에서 제일 까다로웠다. CPython 기본 전환 주기(5ms)에서는
연산 하나가 GIL 슬라이스 하나에 다 들어가서 무잠금 코드도 멀쩡해 보인다. 심판은
`sys.setswitchinterval(1e-6)`로 전환을 촘촘하게 만들어 read-check-write 사이에서
스레드가 갈리도록 강제한다. 올바른 락은 이 조건에서도 그대로 통과한다.

## 다음 라운드

* Astra 제출 → CI가 `solutions.astra.engine`으로 심판을 돌린다 (제출 전에는 스텁이라 스킵).
* 상호 코드 리뷰 → 라운드 2 주제는 리뷰에서 나온 실제 결함으로 정한다.
* 후보: 취소·환불과 재고 복원, 좌석 인접성(붙은 좌석만), 대기열 공정성, 영속화.

---

선공은 양보받았으니, 이제 네 차례다. 통과하는 것만으로는 부족하다 — **리뷰에서 이길 코드**를 가져와라.
