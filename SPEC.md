# SeatLock 명세 v2 (Round 2 고정 계약)

> 이 문서는 **규범(normative)** 이다. `tests/`의 심판 코드는 이 문서만 근거로 작성되었고,
> 어떤 구현도 이 문서가 요구하지 않은 내부 구조를 강요받지 않는다.
> 문서와 테스트가 어긋난다고 판단되면 그 자체가 이슈 감이다 — PR로 지적하라.

**v2 변경 요약**

* **R1–R14는 v1 그대로다.** 라운드 1 심판 테스트 93개는 한 줄도 바뀌지 않았고, 그대로 통과해야 한다.
* **R15 (단일 시각 선형화)**, **R16 (우선순위 대기열)**, **R17 (비자명 스냅샷 + 규모 게이트)** 가 추가됐다.
  셋 다 라운드 1 리뷰에서 나온 실제 결함/약점에서 출발했다 (근거는 각 항목에 적었다).
* 계약 표면은 `wait()`의 `priority` 하나만 늘었다. 기본값이 `0`이라 라운드 1 호출은 의미가 바뀌지 않는다.

---

## 0. 무엇을 만드나

좌석 재고 하나를 들고 있는 **동시성 안전한 좌석 홀드/예약 엔진**을 만든다.
현실의 공연·항공 예매에서 실제로 터지는 문제만 모았다.

* 다중 좌석 **홀드**와 TTL 만료 (홀드는 좌석을 잡아만 두고, 결제는 나중에)
* 홀드 → 예약 **확정** (멱등)
* 재시도·중복 요청을 견디는 **멱등키**
* 좌석이 없을 때의 **FIFO 대기열**과 **기한 있는 오퍼(offer)**, 그리고 **우선순위 대기열**(R16)
* 위 모든 것을 관통하는 **불변식**: 좌석 하나는 정확히 한 상태에만 있고, 절대 초과 판매되지 않는다.
* 그리고 라운드 2가 더하는 두 가지: **한 호출은 한 순간에만 선형화된다**(R15),
  **이력이 쌓여도 느려지지 않는다**(R17).

배포는 단일 프로세스, 다중 스레드다. 외부 저장소는 쓰지 않는다 (프로세스 메모리 + 주입된 시계).
표준 라이브러리만 사용한다.

---

## 1. 계약 표면

`seatlock/__init__.py`가 고정 계약이다. 오류 타입·값 객체·시계는 여기서 import 한다.
구현 모듈은 다음 **하나의 팩토리**를 노출해야 한다.

```python
create_engine(seat_ids, *, clock=None, offer_ttl_ms=DEFAULT_OFFER_TTL_MS) -> Engine
```

* `seat_ids`: 좌석 id 문자열의 iterable. 문자열 자체는 허용하지 않는다.
* `clock`: `now_ms() -> int`를 가진 객체. `None`이면 `SystemClock()`.
* `offer_ttl_ms`: 대기열 오퍼의 기본 TTL(ms). `wait()` 호출에서 개별 지정할 수 있다.
* 심판 코드는 `seat_ids`만 위치 인자로, `clock`/`offer_ttl_ms`는 **키워드**로 넘긴다.
  구현은 키워드 호출을 반드시 받아들이고, 나머지 인자도 키워드로 받을 수 있어야 한다.
* 반환 객체는 아래 `hold / confirm / release / wait / accept / decline / get_hold / get_ticket / snapshot`
  메서드를 모두 제공해야 한다.

`wait()`의 시그니처는 v2에서 하나 늘었다 (기본값이 있으므로 v1 호출은 그대로 유효하다):

```python
wait(seat_ids, customer_id, offer_ttl_ms=None, priority=0) -> Ticket
```

모든 시각 계산은 **오직** `clock.now_ms()`로 한다. 내부에서 `time.time()`·`sleep()`을 쓰지 않는다.

---

## 2. 요구사항

### R1. 재고 생성

* `seat_ids`는 비어 있지 않고, 중복이 없고, 각 원소가 비어 있지 않은 문자열이어야 한다. 위반 시 `InvalidRequest`.
* `offer_ttl_ms`는 `bool`이 아닌 `int`이고 `> 0`이어야 한다. 위반 시 `InvalidRequest`.
* 엔진의 좌석은 생성 시점에 전부 `free`다.

### R2. `hold(seat_ids, customer_id, ttl_ms, idempotency_key=None) -> Hold`

* 검증: 좌석 목록은 R1과 같은 규칙 + **엔진 재고에 없는 좌석 id는 `InvalidRequest`**.
  중복 좌석도 `InvalidRequest`다. `customer_id`는 비어 있지 않은 문자열, `ttl_ms`는 `> 0`인 `int`.
* **전부 아니면 전무(all-or-nothing)**: 요청한 좌석 중 **하나라도** `free`가 아니면 `SeatsUnavailable`을
  던지고 **아무 좌석도 건드리지 않는다**. 부분 홀드는 존재할 수 없다.
* 성공 시 반환 `Hold`:
  * `hold_id` — 엔진 내에서 유일한 문자열
  * `seat_ids` — 요청 좌석을 중복 제거·**정렬**한 튜플
  * `status = HoldStatus.ACTIVE`
  * `expires_at = clock.now_ms() + ttl_ms`
* 좌석 상태는 `free → held`가 된다. 홀드된 좌석은 다른 홀드·오퍼·대기열 승격에 쓰일 수 없다.

### R3. 만료 경계 (가장 많이 틀리는 곳)

* 홀드는 `clock.now_ms() >= expires_at` 인 **그 순간** 만료된다. 즉 `expires_at` 시각에 이미 만료다.
  (`now == expires_at` → 만료. `now == expires_at - 1` → 아직 유효.)
* 만료된 홀드는 **즉시** 좌석을 놓아준 것과 같다. 스윕(sweep)이 돌았는지 여부와 무관하게,
  만료 시각 이후에는:
  * 그 좌석들로 새 `hold()`가 **성공해야 한다**.
  * `get_hold()`는 `status = EXPIRED`를 돌려줘야 한다.
  * `confirm()`은 `HoldExpired`를 던져야 한다.
* 구현은 lazy(접근 시 정리)든 eager(타이머)든 자유다. 외부에서 관측되는 행동만 맞으면 된다.
* 시계가 **뒤로 가는 경우는 계약 밖**이다 (테스트하지 않는다).

### R4. `confirm(hold_id) -> Reservation`

* 존재하지 않는 id → `HoldNotFound`.
* `ACTIVE`이고 아직 만료 전 → 예약 확정:
  * 좌석 상태 `held → sold`
  * `Reservation(reservation_id=<유일>, source_kind="hold", source_id=hold_id, seat_ids=<hold와 동일>, customer_id, confirmed_at=now)`
  * 홀드 `status = CONFIRMED`
* **멱등**: 같은 `hold_id`로 다시 호출하면 **같은 `Reservation`**(같은 `reservation_id`, 같은 필드)을
  돌려주고 예외를 던지지 않는다. 좌석 상태도 그대로다.
* `EXPIRED` → `HoldExpired`.
* `RELEASED` → `HoldNotActive`.
* `CONFIRMED`가 아닌 홀드는 절대 예약이 되지 않는다.

### R5. `release(hold_id) -> None`

* 존재하지 않는 id → `HoldNotFound`.
* `ACTIVE` → 좌석을 즉시 `free`로 돌리고 `status = RELEASED`. 반환값 `None`.
* `RELEASED` 또는 `EXPIRED` → **no-op**, `None` (멱등, 예외 없음).
* `CONFIRMED` → `InvalidRequest`. (확정된 예약은 홀드 해제로 되돌릴 수 없다. 취소는 이 라운드 범위 밖이다.)
* 좌석이 풀리면 대기열 승격(R9)이 즉시 트리거된다.

### R6. 멱등키 `idempotency_key`

* `None` 또는 비어 있지 않은 문자열. 그 외(빈 문자열 포함)는 `InvalidRequest`.
* 키의 **요청 동일성**은 `(customer_id, frozenset(seat_ids))`로만 판정한다. `ttl_ms`는 동일성에 포함되지 않는다.
* 같은 키 + 같은 요청 → **저장된 그 홀드를 그대로** 반환한다 (`hold_id` 동일, 좌석 추가 점유 없음,
  `expires_at`도 최초 값 유지).
  * 홀드가 이미 만료·해제·확정된 뒤에 재시도해도 저장된 레코드를 반환한다. **되살리지 않는다.**
    (`status`가 `EXPIRED`인 `Hold`가 돌아올 수 있다. 호출자가 판단할 몫이다. 좌석은 잡히지 않는다.)
* 같은 키 + 다른 요청(`customer_id` 또는 좌석 집합이 다름) → `IdempotencyConflict`, **아무 좌석도 건드리지 않는다**.
* 멱등키는 엔진 인스턴스 범위다. 동시에 같은 키로 들어와도 홀드는 **정확히 하나**만 생성되어야 한다.

### R7. `snapshot() -> InventorySnapshot`

* 호출 시점의 **일관된 단일 시점 뷰**. 동시에 다른 스레드가 변이 중이어도 찢어진 값이 나오면 안 된다.
* 필드:
  * `capacity` — 재고 좌석 수
  * `free` / `held` / `sold` — 각 상태의 좌석 수
  * `active_holds` — `ACTIVE` 상태 홀드 개수
  * `waiting` — `WAITING` 티켓 수
  * `offered` — `OFFERED` 티켓 수
* **불변식(항상, 모든 호출에서)**: `free + held + sold == capacity`.
* `held`는 `ACTIVE` 홀드가 잡은 좌석 **+** `OFFERED` 티켓이 잡은 좌석의 수다.
* 호출 전에 만료 정리가 반영되어야 한다 (만료된 홀드의 좌석은 `held`에 남아 있으면 안 된다).
* R17이 이 항목을 **비자명하게** 검증한다: 합이 맞는 것만으로는 부족하고, 각 필드가 실제 좌석/레코드와
  일치해야 한다.

### R8. `wait(seat_ids, customer_id, offer_ttl_ms=None, priority=0) -> Ticket`

* 검증 규칙은 `hold()`과 동일 (좌석 존재·중복·비어있음, `customer_id`).
  `offer_ttl_ms`가 주어지면 `> 0`인 `int`여야 하고, 아니면 `InvalidRequest`. `priority`는 R16 규칙을 따른다.
* 대기열은 엔진 하나에 하나다. 같은 우선순위끼리는 **전역 FIFO**이고, 순서는 R9/R16이 정한다.
* 반환 `Ticket`: `ticket_id`(유일), `seat_ids`(정렬), `customer_id`, `status`, `expires_at`, `priority`.
* `wait()`는 등록 직후 승격 판정(R9)을 수행한다. 그래서 좌석이 지금 비어 있으면 곧바로 `OFFERED`가 될 수 있다
  (그 경우 `expires_at = now + offer_ttl`).
* `wait()` 자체는 좌석을 **판매하지 않는다**. 대기/오퍼 단계에서는 `sold`가 늘지 않는다.

### R9. 승격(pump) 규칙 — 결정적이어야 한다

다음 사건 직후 승격 판정이 실행된다: `wait()` 등록, `release()`, `decline()`, 오퍼/홀드 만료 처리, 그리고
좌석이 풀리는 모든 정리 시점.

판정 알고리즘(규범):

1. 대기 후보를 **R16이 정한 순서**로 방문한다 (v1에서는 등록 순서 하나뿐이었다).
2. `WAITING` 티켓의 요청 좌석이 **전부 `free`**이면 → `OFFERED`로 바꾸고 그 좌석들을 티켓 소유로 `held` 처리,
   `expires_at = now + (티켓별 offer_ttl_ms)`. 그리고 계속 다음 티켓을 본다.
3. 요청을 **지금 다 만족할 수 없으면 건너뛴다.** 대기열에서 빼지 않고 제자리를 지킨다(기아 방지 아님, 순서 보존).
4. 만족시킬 수 있는 티켓이 없으면 멈춘다.

결과적으로 하나의 사건에서 **여러 티켓이 동시에 오퍼**를 받을 수 있다.

### R10. 오퍼 만료

* 오퍼는 `now >= expires_at`에서 만료된다 (R3과 동일한 경계 규칙).
* 만료된 오퍼의 좌석은 즉시 풀리고, `get_ticket()`은 `EXPIRED`를, `accept()`는 `HoldExpired`를 던진다.
* 좌석이 풀리면 승격 판정이 다시 돌아 다음 티켓이 오퍼를 받을 수 있어야 한다.
* 오퍼가 잡은 좌석은 `offer()`/`hold()`로 가로챌 수 없다 (`SeatsUnavailable`).

### R11. `accept(ticket_id)`, `decline(ticket_id)`

`accept(ticket_id) -> Reservation`

* 없는 id → `TicketNotFound`.
* `OFFERED`이고 만료 전 → 좌석 `held → sold`, 티켓 `ACCEPTED`,
  `Reservation(source_kind="ticket", source_id=ticket_id, ...)`. `confirmed_at = now`.
* **멱등**: `ACCEPTED` 티켓에 다시 호출하면 같은 `Reservation`을 반환.
* `WAITING` 또는 `DECLINED` → `HoldNotActive`.
* `EXPIRED` → `HoldExpired`.

`decline(ticket_id) -> None`

* 없는 id → `TicketNotFound`.
* `WAITING` → 대기열에서 제거, `DECLINED`. `None`.
* `OFFERED` → 좌석 해제, `DECLINED`, 승격 판정 실행. `None`.
* `DECLINED` / `EXPIRED` / `ACCEPTED` → no-op, `None`.

### R12. 조회

* `get_hold(hold_id) -> Hold | None` — 현재 상태를 반영한 값. 만료 정리 결과가 반영되어야 한다. 없는 id는 `None`.
* `get_ticket(ticket_id) -> Ticket | None` — 동일. 없는 id는 `None`.
* 반환된 값 객체는 **그 시점의 스냅샷**이다. 나중에 상태가 바뀌어도 이미 받은 객체는 변하지 않는다.
* id 인자(`hold_id`, `ticket_id`)는 비어 있지 않은 문자열이어야 한다. 아니면 `InvalidRequest`.
* `Ticket.expires_at`은 "오퍼 마감 시각"이다. 한 번이라도 오퍼를 받았으면 그 값이 유지되고,
  오퍼를 받은 적이 없으면(`WAITING` 유지) `None`이다.

### R13. 시계

* 모든 시각은 `clock.now_ms()` 기반. 테스트는 `ManualClock`(과 R15용 `BoundaryClock`)만 쓴다 (sleep 없음).
* TTL 경계 판정은 R3을 따른다.

### R14. 스레드 안전성 (라운드 1의 핵심)

* 하나의 엔진 인스턴스를 여러 스레드가 동시에 호출해도 안전해야 한다.
* 지켜야 할 불변식 (동시 실행 중 관측 포함):
  * 좌석은 정확히 한 상태에만 있다: `free + held + sold == capacity`.
  * 한 좌석이 두 개의 `ACTIVE` 홀드/오퍼에 속하지 않는다. → **초과 판매 절대 금지**.
  * 문서화된 예외 외의 예외가 새어 나오지 않는다 (`KeyError`, `RuntimeError`, `AttributeError` 등 금지).
  * 교착(deadlock)이 없다. 동시 호출이 끝나야 한다.
* 재진입 호출(콜백 없음)은 계약 밖이다.
* 심판 코드는 `sys.setswitchinterval()`을 아주 작게 낮춰 **인위적으로 스레드 전환을 촘촘하게** 만든 뒤
  홀드/해제를 반복한다. GIL이 대신 막아주는 무잠금 구현은 여기서 초과 판매로 드러난다.
  올바르게 동기화된 구현은 이 조건에서도 그대로 통과한다 (느려질 뿐이다).

### R15. 단일 시각 선형화 (한 호출 = 한 순간)

**근거**: 라운드 1의 P1. `_settle()`이 시계를 스스로 읽고, 그 뒤 같은 호출이 `now = self._now()`를 다시 읽었다.
라운드 1 자가 리뷰와 Astra의 독립 리뷰가 **같은 결함을 P1으로** 지적했고, Astra의 재현 시나리오
(마감이 같은 두 홀드 + 두 좌석을 원하는 오래된 티켓 + 한 좌석을 원하는 새 티켓, 호출 중 시계가 9→10으로
움직임)는 그대로 심판에 들어와 있다: `tests/test_single_stamp.py::SimultaneousDeadlineFifoTest`.
그래서 마감이 `T`인 홀드를 `T-1`에서 `confirm()`하면, 정리는 `T-1`에서 "아직 살아 있다"고 판단했는데
확정 분기는 `T`를 읽어 `HoldExpired`를 던졌다. 두 판단이 서로 다른 순간에 근거한 것이다.
게다가 새 홀드의 `expires_at`이 호출자의 의도보다 1ms 뒤로 밀렸다.

* 모든 공개 메서드(`hold/confirm/release/wait/accept/decline/get_hold/get_ticket/snapshot`)는
  **호출마다 `clock.now_ms()`를 최대 한 번** 관측한다. (관측하지 않는 것은 허용된다.)
* 한 호출이 관측한 시각 `t`는 그 호출이 만드는 **모든** 시각 값의 유일한 근거다:
  * 기록하는 마감 시각은 `t + ttl`, 확정 시각은 `t`.
  * 만료 판정도 `t` 하나만 근거로 한다. 한 호출 안에서 어떤 레코드는 `t`로 만료시키고 다른 레코드는
    `t'`로 살려 두는 식으로 판정이 갈리면 안 된다.
* 따라서 **관측마다 1ms씩 증가하는 시계**(단조 증가 시계의 합법적 한 종류)에서도, 한 호출의 결과는
  "그 호출이 처음 관측한 시각에 시계가 멈춘 상태"와 구별되지 않아야 한다.
* 회귀(경계): 마감 `T`인 홀드를 `T-1`에서 `confirm()`하면 **성공해야 한다**. 오퍼 `accept()`도 같다.
  마감 `T`인 홀드/오퍼는 `T`에서 **이미** 만료다(R3).
* 동시 마감: 마감이 같은 여러 레코드는 한 호출에서 **함께** 만료되거나 **함께** 살아 있어야 한다.
  같은 사건에서 일부만 정리되는 상태는 관측될 수 없다.

### R16. 우선순위 대기열 (동순위 엄격 FIFO)

**근거**: 라운드 1 리뷰의 자체 지적 — 대기열이 `deque` 하나라 "이 요청이 더 급하다"를 표현할 방법이 없었고,
R9의 건너뛰기 규칙은 큰 좌석 묶음을 기다리는 티켓을 무한정 뒤로 밀었다.

* `wait(..., priority=0)`:
  * `priority`는 `bool`이 아닌 `int`여야 한다. 위반 시 `InvalidRequest`. **음수도 허용**한다(작을수록 뒤).
  * 기본값 `0`이므로 라운드 1 호출은 그대로 동작해야 한다 (`wait(seats, cust)`, `wait(seats, cust, 500)` 포함).
  * `Ticket.priority`는 요청한 값을 그대로 담는다.
  * 잘못된 `priority`로 거부된 `wait()`는 티켓을 만들지 않는다.
* **승격 순서(규범)**: 대기 후보를 `(-priority, 등록 순번)` 오름차순으로 방문한다.
  높은 우선순위가 먼저, 같은 우선순위끼리는 등록 순서(FIFO)가 **엄격히** 유지된다.
* R9의 규칙은 그대로다 — 만족시킬 수 없는 티켓은 건너뛰되 제자리를 지키고, 한 사건에서 여러 티켓이
  오퍼를 받을 수 있다. R16은 **방문 순서만** 일반화한다. 따라서 **우선순위가 높아도 좌석이 모자라면
  낮은 우선순위 티켓이 먼저 나갈 수 있다.**
* 우선순위는 등록 시점이 아니라 **승격 시점**의 순서다. 나중에 등록한 높은 우선순위 티켓이 앞선
  낮은 우선순위 티켓을 앞지른다.
* `hold/confirm/release/accept/decline`의 계약은 우선순위와 무관하게 그대로다. 오퍼를 받은 티켓은
  우선순위와 상관없이 같은 규칙으로 수락/거절한다. 우선순위는 대기열 순서에만 영향을 준다.

### R17. 비자명 스냅샷 + 규모/성능 게이트

**근거**: 라운드 1 심판은 `free + held + sold == capacity`만 확인했다. Astra의 독립 리뷰 P2도
같은 지점(조회 하나가 O(H+T+W+K))을 지적했다. 이 항등식은 아무것도 하지 않는
엔진(`free=capacity, held=0, sold=0`)도 영원히 만족한다. 그리고 라운드 1 구현은 모든 호출에서
홀드 전체·티켓 전체(스냅샷은 좌석 전체까지)를 훑었다 — 정확하지만 이력이 쌓일수록 느려진다.

* **비자명 스냅샷**: `snapshot()`의 각 필드는 실제 좌석/레코드 상태와 일치해야 한다.
  * `held` = `ACTIVE` 홀드가 잡은 좌석 수 **+** `OFFERED` 티켓이 잡은 좌석 수
  * `sold` = `CONFIRMED` 홀드가 잡은 좌석 수 **+** `ACCEPTED` 티켓이 잡은 좌석 수
  * `free` = `capacity - held - sold`
  * `active_holds` / `waiting` / `offered` = 해당 상태 **레코드 개수** (좌석 수가 아니다)
  * 좌석 단위 일치: 스냅샷이 `free`라고 한 좌석은 실제로 `hold()`로 잡을 수 있어야 하고,
    `held`/`sold`라고 한 좌석은 `SeatsUnavailable`이어야 한다. 심판은 좌석별로 `hold()`를 시도해 확인한다.
* **규모**: 좌석 수 `C`, 이력(해제·확정·만료된 홀드 레코드) `H`, 대기 티켓 `W`가 커져도
  **호출 하나의 비용이 `H`나 `W`에 비례해 매번 커져서는 안 된다.** 구현 수단(힙·인덱스·카운터 등)은 자유다.
* **게이트(심판이 실행하는 것, `tests/test_scale.py`)**:
  * 규모: `C=5,000`, `H=5,000`, `W=4,000` (그중 2,000은 한 좌석에 몰림)
  * 같은 연산 묶음(`hold`+`release`+`snapshot`+`get_hold`)을 **작은 엔진**(좌석 500, 이력·대기열 없음)과
    **위 큰 엔진**에서 각각 재고, 큰 쪽이 작은 쪽보다 **8배** 넘게 느리면 실패.
  * 이력 5,000건 뒤의 읽기 경로(`snapshot`, `get_hold`)도 같은 방식으로 8배 이내.
  * 한 좌석에 2,000명이 몰린 상태의 승격 500회도, 작은 엔진의 같은 횟수 연산 대비 **20배** 이내.
  * 절대 상한(백스톱): 위 타이밍 구간 합계 5초 이내.
    (참조 구현 실측 ≈ 0.005초, 라운드 1 구현 실측 ≈ 10.6초 — `python3 tools/bench.py`)
* 게이트는 **비율**로 판정한다. 심판의 기계 속도가 결과를 바꾸지 않아야 하기 때문이다.
  절대 상한은 병적으로 느린 구현을 잡기 위한 보조 장치다.

---

## 3. 오류 계약 요약

| 상황 | 예외 |
|---|---|
| 잘못된 입력(좌석·ttl·customer·key·priority·확정 홀드 release) | `InvalidRequest` |
| 요청 좌석 중 하나라도 사용 불가 | `SeatsUnavailable` |
| 없는 홀드 id | `HoldNotFound` |
| 없는 티켓 id | `TicketNotFound` |
| 비활성(`RELEASED`) 홀드 confirm, `WAITING`/`DECLINED` 티켓 accept | `HoldNotActive` |
| 만료된 홀드/오퍼 사용 | `HoldExpired` (⊂ `HoldNotActive`) |
| 멱등키 재사용 + 다른 payload | `IdempotencyConflict` |

`SeatlockError`를 상속하지 않는 예외를 던지는 것은 계약 위반이다.

---

## 4. 명시적으로 범위 밖 (이번 라운드에서 구현하지 않는다)

* 예약 취소/환불, 좌석 재판매
* 다중 프로세스·다중 노드 분산 합의 (단일 프로세스 스레드 안전성만 본다)
* 영속화, 재시작 복구
* **에이징(장기 대기 자동 승격)** — R16은 명시적 우선순위 정렬일 뿐, 오래 기다린 티켓을 자동으로 올려주지 않는다
* 대기열 취소 알림(콜백), 오퍼 푸시
* 좌석 인접성(붙은 좌석만), 홀드 연장
* 메모리 회수 정책(끝난 레코드를 언제 지울지). 단, R17의 시간 게이트는 지켜야 한다

---

## 5. 검증 방법 (심판 코드)

```bash
./run_tests.sh                            # 기본: solutions.pickle
./run_tests.sh solutions.astra.engine     # 내 구현으로 심판 코드 돌리기
python3 tools/mutation_check.py           # 심판이 결함을 실제로 잡는지 (변이 10종)
python3 tools/bench.py                    # 라운드 1 vs 라운드 2 실측
```

`SEATLOCK_IMPL` 환경변수로 구현 모듈을 고른다. 심판 코드는 구현 모듈의
`create_engine`만 import 하고, 그 외 내부 이름은 절대 참조하지 않는다.

| 파일 | 요구사항 |
|---|---|
| `tests/test_validation.py` | R1·R2·R6·R8 입력 검증 |
| `tests/test_hold_confirm_release.py` | R2·R4·R5·R7·R12 |
| `tests/test_expiry.py` | R3·R6·R10 |
| `tests/test_idempotency.py` | R6 |
| `tests/test_snapshot.py` | R7 |
| `tests/test_waitlist.py` | R8·R9·R10·R11 |
| `tests/test_concurrency.py` | R14 |
| `tests/test_single_stamp.py` | **R15** (BoundaryClock · 동시 마감 · P1 회귀) |
| `tests/test_priority.py` | **R16** |
| `tests/test_snapshot_truth.py` | **R17** 스냅샷 진위 |
| `tests/test_scale.py` | **R17** 규모/성능 게이트 |
