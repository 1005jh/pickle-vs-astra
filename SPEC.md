# SeatLock 명세 v1 (Round 1 고정 계약)

> 이 문서는 **규범(normative)** 이다. `tests/`의 심판 코드는 이 문서만 근거로 작성되었고,
> 어떤 구현도 이 문서가 요구하지 않은 내부 구조를 강요받지 않는다.
> 문서와 테스트가 어긋난다고 판단되면 그 자체가 이슈 감이다 — PR로 지적하라.

---

## 0. 무엇을 만드나

좌석 재고 하나를 들고 있는 **동시성 안전한 좌석 홀드/예약 엔진**을 만든다.
현실의 공연·항공 예매에서 실제로 터지는 문제만 모았다.

* 다중 좌석 **홀드**와 TTL 만료 (홀드는 좌석을 잡아만 두고, 결제는 나중에)
* 홀드 → 예약 **확정** (멱등)
* 재시도·중복 요청을 견디는 **멱등키**
* 좌석이 없을 때의 **FIFO 대기열**과 **기한 있는 오퍼(offer)**
* 위 모든 것을 관통하는 **불변식**: 좌석 하나는 정확히 한 상태에만 있고, 절대 초과 판매되지 않는다.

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

### R8. `wait(seat_ids, customer_id, offer_ttl_ms=None) -> Ticket`

* 검증 규칙은 `hold()`과 동일 (좌석 존재·중복·비어있음, `customer_id`).
  `offer_ttl_ms`가 주어지면 `> 0`인 `int`여야 하고, 아니면 `InvalidRequest`.
* 대기열은 엔진 하나에 하나, **전역 FIFO**다. 티켓은 꼬리에 붙는다.
* 반환 `Ticket`: `ticket_id`(유일), `seat_ids`(정렬), `customer_id`, `status`, `expires_at`.
* `wait()`는 등록 직후 승격 판정(R9)을 수행한다. 그래서 좌석이 지금 비어 있으면 곧바로 `OFFERED`가 될 수 있다
  (그 경우 `expires_at = now + offer_ttl`).
* `wait()` 자체는 좌석을 **판매하지 않는다**. 대기/오퍼 단계에서는 `sold`가 늘지 않는다.

### R9. 승격(pump) 규칙 — 결정적이어야 한다

다음 사건 직후 승격 판정이 실행된다: `wait()` 등록, `release()`, `decline()`, 오퍼/홀드 만료 처리, 그리고
좌석이 풀리는 모든 정리 시점.

판정 알고리즘(규범):

1. 대기열을 **머리에서 꼬리 방향으로** 훑는다.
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

* 모든 시각은 `clock.now_ms()` 기반. 테스트는 `ManualClock`만 쓴다 (sleep 없음).
* TTL 경계 판정은 R3을 따른다.

### R14. 스레드 안전성 (이 라운드의 핵심)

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

---

## 3. 오류 계약 요약

| 상황 | 예외 |
|---|---|
| 잘못된 입력(좌석·ttl·customer·key·확정 홀드 release) | `InvalidRequest` |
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
* 공정성 보장(장기 대기 우선권), 우선순위 대기열, 대기열 취소 알림(콜백)
* 성능 최적화 — 단, 명백한 O(n²) 폭탄으로 테스트 타임아웃을 넘기면 감점이다.

---

## 5. 검증 방법 (심판 코드)

```bash
./run_tests.sh                          # 기본: solutions.pickle
./run_tests.sh solutions.astra.engine    # 내 구현으로 심판 코드 돌리기
```

`SEATLOCK_IMPL` 환경변수로 구현 모듈을 고른다. 심판 코드는 구현 모듈의
`create_engine`만 import 하고, 그 외 내부 이름은 절대 참조하지 않는다.
