# Django 쇼핑몰 API

[![Django CI](https://github.com/gotoUSA/selfhealing/actions/workflows/django-ci.yml/badge.svg)](https://github.com/gotoUSA/selfhealing/actions/workflows/django-ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-5.2-092E20?logo=django&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15-316192?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![Celery](https://img.shields.io/badge/Celery-5.5-37814A?logo=celery&logoColor=white)

토스페이먼츠 결제, JWT와 소셜 로그인, 포인트, 비동기 주문 처리가 있는 Django REST API. 2025년 8월부터 12월까지 만든 개인 프로젝트다.

**이 레포 이름이 `selfhealing`인 이유**: 결제 흐름을 만들다가 "결제가 실패하면 이 주문은 어떻게 되나"를 파기 시작했고, 그 답(서킷 브레이커, 재시도, 실패 요청 보관과 재실행)을 이 레포 안에서 직접 구현했다. 2025년 12월 그 계층을 독립 패키지로 떼어 냈고(따로따로 있던 것들을 합치면 제품이 되겠다고 봤다), 2026년 3월 별도 레포로 옮긴 뒤 [baldurhq/baldur](https://github.com/baldurhq/baldur)가 됐다. 이 레포에는 쇼핑몰과, 라이브러리가 되기 전의 결제 복구 코드(`shopping/services/payment_recovery_service.py`, 첫 커밋 2025-12-08)가 남아 있다.

---

## 코드를 보러 오셨다면

파일 200개를 다 읽을 필요는 없다. 설계 결정이 드러나는 곳만 짚으면:

| 주제 | 위치 | 한 줄 |
|---|---|---|
| 재고 차감 동시성 | `shopping/services/order_service.py` `_create_order_items_and_decrease_stock` | `select_for_update` 행 락 + `F("stock") - qty`로 검사와 갱신을 DB 안에서, 상품 ID 순으로 잠가 다품목 주문끼리의 데드락 방지. 재고 1개에 스레드 N개 → 성공 정확히 1 (`tests/integration/test_order_concurrency.py`) |
| 웹훅 진위와 멱등성 | `shopping/webhooks/toss_webhook_view.py`, `shopping/services/toss_webhook_service.py` `handle_payment_done` | 토스 결제 웹훅엔 서명이 없어 본문을 믿지 않고 `paymentKey`로 결제 조회 API를 다시 불러 그 응답으로 처리(`test_webhook_authenticity.py`). 그 위에 Redis TTL 60초(빠른 필터. 키는 커밋 뒤에만 `cache.add`로 넣어 롤백된 처리는 흔적을 안 남긴다, `test_webhook_l1_marking.py`) → Payment 행 락 + `is_paid` 검사(진짜 보장) → Order 상태 검사. confirm 응답과 웹훅의 순서가 뒤바뀌어도 한 번만 처리 (`test_confirm_webhook_race.py`) |
| 결제 승인: 외부 API를 트랜잭션 밖으로 | `shopping/services/payment_service.py` `confirm_payment_sync` vs `confirm_payment_async` | 같은 파일에 두 버전. sync는 행 락을 쥔 채 결제사 HTTP를 기다리고(커넥션과 워커가 묶임), async는 `in_progress`로 바꾸고 커밋한 뒤 Celery 체인(`external_api` 큐 → `payment_critical` 큐)으로 넘긴다. 뷰는 async를 쓴다 |
| 트랜잭션 범위와 Celery 발행 시점 | `order_service.py` `create_order_hybrid` | Order 한 행만 짧은 트랜잭션으로 만들고 **커밋 뒤에** `.delay()`. 워커는 다시 행 락을 잡고 재고와 포인트를 처리, 실패 시 `failed` + 재고 복구. 커밋 뒤 발행이 실패하거나 워커가 메시지를 잃어 한 번도 처리되지 못한 주문(`pending`, 항목 0개)은 2분마다 도는 `republish_stalled_orders`가 5분 뒤 다시 발행하고, 결제 만료 시간까지 안 되면 실패로 닫고 장바구니를 복구한다. 주문 행 자체가 "아직 처리되지 않은 메시지" 표시다. 태스크는 `acks_late`라 처리 중 워커 프로세스가 죽으면 곧바로 재배달되고, 행 락 + `pending` 재검사로 두 번 와도 한 번만 처리 (`shopping/tests/tasks/test_order_republish.py`) |
| Celery 재시도 정책 | `shopping/tasks/payment_tasks.py` `call_toss_confirm_api` | 토스 오류 코드를 비재시도/재시도/5xx/기타 4xx로 분류(`shopping/constants.py`). 수동 `self.retry`에도 데코레이터의 지수 백오프 + jitter가 실제로 적용되게 countdown을 직접 계산한다(`shopping/tasks/retry_policy.py`. Celery는 이 옵션을 `autoretry_for`에서만 써서, 그전엔 모든 재시도가 180초 고정이었다). 외부 API 큐(`external_api`)는 전용 워커(`celery_worker_external`)가 처리해 결제사 지연이 주문 처리와 결제 마감을 막지 않는다. 큐만 나누고 워커를 같이 쓰면 격리가 없다(토스 15초 지연 중 주문 확정 0.1초 → 8.8초, 워커 분리 뒤 0.07초). 타임아웃 뒤 재시도가 `ALREADY_PROCESSED_PAYMENT`를 받으면 롤백하지 않고 결제 조회 API로 대사해 승인이면 정상 마감, 조회도 안 되면 롤백 대신 운영자 알림. HTTP 타임아웃(연결 3초, 읽기 20초)을 태스크 제한(25초)보다 짧게 둬 느린 응답도 같은 대사 경로를 타고, 재시도를 기다리는 동안 결제는 `in_progress`로 남는다. 실패 처리한 결제에 토스 승인(DONE) 웹훅이 오면 무시하지 않고 운영자 알림. 결제 마감 재시도가 소진되거나 승인 체인이 멈춰 `in_progress`로 10분 넘게 남은 결제는 `reconcile_stalled_payments`(5분)가 토스 조회로 대사해 승인됐으면 다시 마감하고, 아니면 롤백하지 않고 한 번 알린다 (`shopping/tests/tasks/test_payment_tasks.py`, `test_task_at_least_once.py`) |
| 두 번 배달돼도 한 번 | `shopping/tasks/point_tasks.py` `add_points_after_payment`, `shopping/tasks/email_tasks.py` | `acks_late`라 워커가 죽으면 같은 메시지가 다시 온다. 적립은 주문 행 락 → "이미 적립했나" 검사 → 적립과 기록을 한 트랜잭션으로(+ 주문당 구매 적립 1건 부분 유니크 제약), 인증 메일은 토큰별 로그가 발송 상태면 건너뛰고, 일반 메일은 Celery task id로 같은 메시지를 알아본다(내용이 같은 두 번의 요청은 두 통). 실패 메일 재발송 스윕은 발송 태스크의 재시도가 끝난 뒤(10분)에만, 최대 3회, 로그를 먼저 집고 보낸다. 워커 프로세스를 죽여 실제로 재배달시키는 실험으로 확인 (`shopping/tests/tasks/test_task_at_least_once.py`) |
| 주문 취소와 반품: 환불 경로 다섯 개, 규칙 하나 | `shopping/services/order_service.py` `cancel_by_customer`, `cancel_order`, `payment_service.py` `cancel_payment` | 돈, 재고, 포인트를 되돌리는 경로는 주문 취소 버튼, 결제 취소 버튼, 토스 취소 웹훅, 미결제 만료 배치, 반품 환불 다섯 곳이다. 주문 행 락을 잡은 뒤 상태를 검사해 다섯 번 동시에 눌러도 한 번만 취소된다(락 한 줄만 빼면 다섯 번 다 성공해 재고가 10개 늘어나는 걸 실험으로 확인). 결제 완료 주문은 주문 취소 버튼으로 눌러도 결제 취소(토스 환불)로 간다. 결제 전 주문은 결제 승인이 진행 중이면 취소하지 않고, 아니면 결제를 먼저 닫아 뒤이은 승인을 막는다(만료 배치와 같은 검사). 가상계좌 입금 대기 주문은 토스 결제 취소 API로 계좌를 먼저 닫고(입금 전이라 환불 계좌 불필요) 취소한다. 예전엔 주문만 취소하고 계좌를 열어 둬서, 입금되면 취소된 주문이 결제 완료로 되살아났다. 결제 마감과 입금 웹훅은 취소된 주문을 결제 완료로 되살리지 않고, 결제 취소는 되돌릴 수 없는 토스 환불 전에 검증을 끝낸다. 예전엔 이 연결들이 빠져서 결제 완료 주문이 환불 없이 취소되거나, 승인 중 취소한 주문이 결제 완료로 되살아났다. 결제 취소는 배송 전 주문만 받고, 배송된 주문의 돈은 반품으로만 환불한다. 반품 환불은 낸 방식대로 나눈다. 반품 상품값 중 포인트로 낸 비율만큼은 포인트로, 나머지는 토스 부분 취소로(원래 배송비 제외) 환불하고, 적립 포인트도 같은 비율만 회수한다. 누적 차이로 계산해 여러 번 나눠 반품해도 합이 정확하고, 다 돌려받기 전까지 주문은 배송 완료로 남아 나머지도 반품할 수 있다. 토스 환불 전에 검증을 끝내고, 반품별 멱등키를 붙여 재시도해도 한 번만 환불된다(토스 환불 뒤 DB 실패 → 재시도를 실험으로 확인). 예전엔 포인트로 낸 몫을 현금과 포인트로 두 번 환불했고, 부분 반품이 주문 전체를 환불 완료로 닫았고, 적립 포인트를 쓴 고객의 반품은 판매자가 누를 때마다 토스 환불만 반복됐고, 배송 완료 주문을 결제 취소로 전액 환불받을 수 있었다 (`shopping/tests/api/order/test_order_cancel_paths.py`, `shopping/tests/api/return/test_return_refund_paths.py`) |
| 포인트: 잔액과 적립 건, 장부 둘 | `shopping/services/point_service.py` `use_points_fifo`, `refund_used_points`, `expire_points` | 사용은 사용자 행을 잠그고 잔액을 다시 본 뒤 만료 임박 순으로 적립 건을 깎는다(잔액 5,000P에 1,000P 주문 6건을 워커에서 동시에 차감 → 5건 확정, 1건 실패를 실험으로 확인). 쓴 포인트 환불은 주문 취소, 결제 취소, 토스 취소 웹훅, 반품, 결제 실패가 모두 같은 함수로 하고, 주문의 사용 이력을 거꾸로 따라 원래 적립 건과 만료일까지 되돌린다(원래 만료일이 이미 지났으면 되돌린 몫은 바로 만료). 만료 배치는 적립 건 하나가 트랜잭션 하나라 한 건이 실패해도 나머지는 만료되고, 실패가 있으면 태스크가 실패로 끝나 재시도한다(이미 만료된 건은 건너뛴다). 만료 예정 화면과 만료 안내 메일은 같은 "남은 양" 계산을 쓴다. 예전엔 고객이 직접 부르는 포인트 환불 API(`/api/points/cancel/`)가 금액과 횟수 제한 없이 열려 있어 포인트를 만들어 결제까지 됐고(테스트 커버리지 PR에 딸려 들어온 엔드포인트, 호출하는 곳이 없어 삭제), 환불이 잔액만 올려 주문하고 취소하면 만료 직전 포인트가 만료 없는 포인트가 됐고, 만료 배치 전체가 한 트랜잭션이라 한 건의 DB 에러가 그날 만료분 전체를 되돌렸는데 결과는 성공으로 남았고, 만료 예정 화면이 이미 쓴 포인트까지 셌다 (`shopping/tests/api/point/test_point_ledger_paths.py`) |
| 상품 카드는 쿼리 모양 하나로 | `shopping/services/product_query_service.py` `product_card_queryset` | 평점, 리뷰 수, 찜 수, 내 찜 여부를 LEFT JOIN 둘 + GROUP BY로 붙였더니 상품×리뷰×찜으로 행이 곱해지고(2만 상품에 64만 행, 700ms), `is_wished`의 CASE가 GROUP BY에 들어가 내가 찜한 상품을 남도 찜하면 목록에 두 번 나왔다. `EXPLAIN`을 보다가 찾았고 상관 서브쿼리(`Subquery`/`Exists`)로 바꿔 상품당 한 행, 1ms. 그 모양(판매자와 카테고리 JOIN + 이미지 prefetch + 통계 서브쿼리)을 상품 카드를 그리는 모든 곳(목록, 장바구니, 주문 상세, 재고 부족)이 이 함수로 가져온다. 목록만 고쳐 뒀을 땐 같은 시리얼라이저를 쓰는 장바구니와 주문 상세가 항목마다 쿼리를 3개씩 더 보냈고 평점과 찜 필드 넷이 응답에서 빠져 있었다. 리뷰 본문은 읽지 않는다(상품당 리뷰 2천 개면 목록 한 번에 2만 4천 행, 쿼리 수는 그대로라 쿼리 수 검사로는 안 보인다). 행 3개와 12개에서 쿼리 수가 같은지, 리뷰를 prefetch나 JOIN 하지 않는지 (`shopping/tests/api/test_query_counts.py`, `test_wishlist.py::TestProductListWishlistStats`) |
| 결제 복구 계층(라이브러리의 원형) | `shopping/services/payment_recovery_service.py` | 서킷 브레이커 확인, 백오프 재시도, DLQ 이동 규칙을 모듈로 만들고 테스트로 검증했다(2025-12-08). **결제 흐름에는 연결되지 않았다.** 설계 문서에 적은 연결(승인 실패 시 `handle_failure` 호출)을 구현하지 않았고, 테스트가 서비스를 직접 불러 초록이라 빠진 걸 몰랐다. 결제에 붙이기 전에 독립 패키지로 떼어 냈고(2025-12-10 분리 계획), 분리 뒤 이 모듈의 DLQ 저장 함수는 옮겨간 모델을 가리켜 동작하지 않는다. 원형 기록으로만 남겨 둔 코드다. 결제 승인과 취소의 실제 복구는 `payment_tasks.py`의 재시도와 대사 스윕이 한다 |

아래 [알려진 한계](#알려진-한계)도 같이 보면 좋다. 위 코드에서 내가 아는 구멍을 적어 뒀다.

## 기능

- **인증**: JWT(access 30분 / refresh 7일, 회전 + 블랙리스트), 소셜 로그인(구글, 카카오, 네이버 OAuth 코드 경로, 응답을 하나로 정규화. 실계정 로그인 확인은 구글과 네이버, 카카오 앱은 정지 상태라 모킹 테스트로만 검증), 이메일 인증, 비밀번호 재설정
- **결제**: 토스페이먼츠 연동(카드/계좌/가상계좌. 가상계좌는 발급, 입금 대기, 입금 완료, 기한 만료, 입금 취소), 결제 조회 API로 진위를 확인하는 웹훅(`PAYMENT_STATUS_CHANGED`, `DEPOSIT_CALLBACK`), 멱등성 키, 결제 취소와 환불, 포인트 전액 결제
- **상품**: 계층형 카테고리(MPTT), 다중 이미지, 리뷰, 상품 문의(Q&A), 판매자 프로필
- **장바구니, 찜**: 재고 검증, 위시리스트
- **주문, 반품**: 주문 생성(동기/비동기 두 경로), 취소 시 재고와 판매량 복구, 미결제 주문은 30분(`ORDER_PAYMENT_TIMEOUT_MINUTES`) 뒤 자동 취소와 재고 반환, 반품 요청
- **포인트**: 등급별 적립률, FIFO 사용과 만료, 만료 예정 알림
- **비동기**: Celery 큐 6개(`external_api`, `payment_critical`, `order_processing`, `points`, `notifications`, `default`)와 워커 2종(외부 API 전용 / 나머지), Beat 스케줄(포인트 만료, 미결제 주문 만료, 미인증 계정 정리, 고아 주문 감지 등)
- **운영**: OpenAPI(drf-spectacular), Prometheus 메트릭, Docker Compose(Grafana 스택 포함), Locust 부하 테스트(`load_tests/`), 카오스 주입(`shopping/chaos/`: 결제 승인 뒤 부분 실패, PG 승인 후 DB 실패 같은 고장을 일부러 만들어 복구 경로를 시험)

## 구조

```
shopping/
├── models/        # User, Product, Category, Cart, Order, Payment, PointHistory, Return, ... (22개)
├── services/      # 비즈니스 로직 (order, payment, toss_webhook, point, cart, return, social_auth, token, ...)
├── views/         # DRF 뷰 (62개 엔드포인트)
├── serializers/
├── tasks/         # Celery 태스크 (payment, order, email, cleanup, point)
├── webhooks/      # 토스 웹훅 진입점 (결제 조회로 진위 확인 → 상태별 디스패치)
├── handlers/      # 실패 요청 재실행 핸들러 (결제 복구 계층)
├── chaos/         # 고장 주입 (CHAOS_MODE 환경변수로 켬)
├── admin/         # Django Admin
└── tests/         # 2,000여 개 (아래 참고)
myproject/
├── settings/      # base / local / test / production + components/
└── celery.py      # 큐, 라우팅, Beat 스케줄
tests/             # hybrid/ (Celery 워커 크래시, 멱등성), integration/ (Kafka, OTEL, 인프라 필요)
load_tests/        # Locust
k8s/               # 배포 매니페스트 (KEDA 스케일링 포함, 실험용)
docker/            # Prometheus / Grafana / Loki / Tempo / OTEL collector 설정
```

## 실행

Docker Desktop이 필요하다.

```bash
git clone https://github.com/gotoUSA/selfhealing.git
cd selfhealing
cp .env.example .env
```

`.env`에서 컨테이너용으로 다섯 줄만 바꾼다:

```
DATABASE_HOST=db
DATABASE_PASSWORD=shopping_pass
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/0
CELERY_RESULT_BACKEND=redis://redis:6379/0
```

```bash
docker-compose up -d                                   # 첫 빌드 2~3분
docker-compose exec web python manage.py migrate
docker-compose exec web python manage.py createsuperuser
docker-compose exec web python manage.py create_test_data --preset basic
```

| 서비스 | URL |
|---|---|
| Swagger | http://localhost:8000/api/docs/swagger/ |
| ReDoc | http://localhost:8000/api/docs/redoc/ |
| Admin | http://localhost:8000/admin/ |
| Flower (Celery) | http://localhost:5555/ |

토스페이먼츠 테스트 키(`TOSS_CLIENT_KEY`, `TOSS_SECRET_KEY`)는 실제 결제 흐름을 볼 때만 필요하다.

Docker 없이 돌리려면 PostgreSQL 15와 Redis 7을 띄우고 `pip install -e ".[dev]"` → `python manage.py migrate` → `runserver` + `celery -A myproject worker` + `celery -A myproject beat`.

## 테스트

```bash
# CI와 같은 실행 (PostgreSQL, Redis 필요)
pytest shopping/tests/ --reuse-db -n 6 --dist loadscope

# 동시성 불변식만 (스레드 + 실제 DB)
pytest shopping/tests/integration/test_order_concurrency.py shopping/tests/integration/test_confirm_webhook_race.py -n 0
```

```
shopping/tests/
├── api/            # 엔드포인트 (919)
├── unit/           # 모델, 서비스, 시리얼라이저 (607)
├── schema/         # OpenAPI 계약, 상태 기반 워크플로, 퍼즈 (288)
├── integration/    # 동시성 불변식, 상태 전이 (71)
├── tasks/          # Celery 태스크 (44)
├── commands/       # management command (38)
└── admin/          # Django Admin (21)
```

기본 `pytest`는 무거운 마커(`concurrency`, `load_test`, `heavy`, `flaky` 등)를 뺀다(`pyproject.toml`의 `addopts` 참고). `tests/hybrid/`와 `tests/integration/`은 Redis/Kafka/OTEL 같은 실제 인프라가 필요하고, 일부는 아래 결제 복구 라이브러리가 설치된 환경에서만 수집된다.

## 결제 복구 계층에 대해

이 레포는 원래 결제 복구 라이브러리(서킷 브레이커, DLQ, 재실행, 감사)를 `selfhealing`이라는 이름의 pip 패키지로 붙여 썼다. 그 패키지는 이 레포에서 추출된 뒤 `baldur`로 개명됐고, 여기 남은 통합 코드는 개명 전 API를 쓴다. 그래서:

- 라이브러리는 **선택 의존성**이다. `myproject/settings/base.py`의 `SELFHEALING_AVAILABLE`이 설치 여부를 보고 앱, 예외 핸들러, URL, Beat 스케줄을 붙이거나 뺀다. 없어도 쇼핑몰은 그대로 동작한다.
- 그 계층이 어떻게 생겼는지는 `shopping/services/payment_recovery_service.py`, `shopping/tasks/payment_recovery_tasks.py`, `shopping/handlers/replay_handlers.py`에서 볼 수 있다. 완성본은 [baldurhq/baldur](https://github.com/baldurhq/baldur).

## 알려진 한계

코드를 읽으면서 확인한 것들이다. 고치는 방법도 같이 적었다.

- **웹훅 계약을 지어낸 채 9개월을 갔다**: 처음 코드는 토스에 없는 `X-Toss-Webhook-Signature` HMAC 서명과 `PAYMENT.DONE` 같은 이벤트 이름을 구현했고, 그 계약을 검증하는 테스트가 초록이어서 아무도 몰랐다. 실제 계약(`PAYMENT_STATUS_CHANGED` + Payment 객체, 결제 웹훅엔 서명 없음)은 토스 문서를 대조하고서야 알았다. 같은 대조에서 가상계좌 승인 응답(`WAITING_FOR_DEPOSIT`)을 결제 완료로 처리하던 것과 취소 사유를 잘못된 필드에서 읽던 것도 나왔다. 외부 API는 문서를 읽고 계약 테스트를 그 문서에서 뽑아야지, 코드에서 뽑으면 안 된다.
- **적립 포인트를 이미 썼으면 웹훅 취소가 포인트를 회수하지 못한다**: 토스가 결제를 취소하거나 가상계좌 입금을 되돌리면(`CANCELED`, `DONE`→`WAITING_FOR_DEPOSIT`) 그 주문으로 적립한 포인트를 FIFO로 회수하는데, 고객이 이미 써 버렸으면 회수할 게 없다. 토스 쪽은 이미 끝난 일이라 주문 상태는 토스를 따라가고, 회수하지 못한 양은 결제 로그(`적립 포인트 미회수`)에 남긴다(입금 되돌림은 주문의 `earned_points`도 지우지 않는다). 자동 차감(음수 잔액)이나 청구는 정책 결정이라 사람이 한다.
- **결제 취소는 PG 취소 성공 뒤 DB 갱신이 실패할 수 있다**: `cancel_payment`는 하나의 `@transaction.atomic` 안에서 토스 취소 API를 부르고(승인의 sync 버전과 같은 모양) 이어서 결제, 재고, 주문, 포인트를 갱신한다. 취소 API가 성공한 뒤 DB 쪽 어느 단계든 실패하면 트랜잭션 전체가 되돌아가 토스는 취소됐는데 우리는 `paid`. 예전엔 "적립 포인트를 회수할 수 있나" 검사가 토스 호출 **뒤**에 있어서, 적립 포인트를 이미 쓴 고객이 취소하면 매번 이렇게 됐다(돈은 환불, 응답은 500). 그래서 검사를 호출 앞으로 옮겼다. 남은 건 예상 밖의 DB 오류뿐이고, 2초 뒤 오는 토스 취소 웹훅이 결제, 주문, 재고, 포인트를 맞춘다. 맞는 처리는 외부 호출 결과를 먼저 기록하는 outbox 테이블인데, 이벤트 테이블을 들이는 설계 결정이라 여기서는 안 했다. 같은 이유로 취소 API가 실패했을 때 남기려는 에러 `PaymentLog`도 안쪽 `atomic`이 savepoint일 뿐이라 바로 뒤 `raise`에 함께 롤백돼 남지 않는다(주석의 "트랜잭션 밖에서 로그 기록"과 반대). 흔적은 애플리케이션 로그뿐이다.
- **승인 재시도가 5xx나 네트워크 오류로 소진되면 조회 없이 롤백한다**: `call_toss_confirm_api`는 `ALREADY_PROCESSED_PAYMENT` 류를 받으면 조회 API로 대사하고, 시간 제한 초과가 소진되면 롤백 대신 알림을 보낸다. 그런데 HTTP 5xx나 `NETWORK_ERROR`(HTTP 타임아웃 포함) 재시도가 소진되면 `get_payment`로 확인하지 않고 결제를 `aborted`로 바꿔 롤백한다. 재시도 응답이 모두 유실됐는데 토스에서는 승인된 경우, 고객 카드는 결제됐지만 주문은 실패로 남을 수 있다. 뒤늦게 `DONE` 웹훅이 오면 `charged_but_failed` critical 알림을 보내므로 사람이 대사하고 환불해야 한다. 소진 분기에서도 `_reconcile_confirmed_payment`와 같은 조회를 거치고, 조회까지 실패하면 `in_progress`로 남겨 알림을 보내면 된다.
- **위 검사를 벗어난 경합으로 취소된 주문에 승인이나 입금이 오면 사람이 환불한다**: 주문 취소가 승인 중인 결제를 막고 입금 대기 계좌를 먼저 닫으므로 정상 경로로는 생기지 않지만, 그래도 오면 결제 마감과 입금 웹훅은 주문을 되살리지 않고 결제를 `done`으로 남긴 뒤 critical 알림을 보낸다(가상계좌 입금분 환불에는 고객 환불 계좌가 필요하다). 환불은 결제 취소 API로 한다(주문이 이미 취소돼 있으면 돈만 환불하고 재고와 포인트는 건드리지 않는다). 자동 환불은 도달할 경로가 없어서 만들지 않았다.
- **반품 환불의 정책 두 가지는 코드로 고정했다**: 원래 배송비는 환불하지 않고(반품 배송비는 현금 몫에서 뺀다), 적립 포인트를 이미 쓴 고객의 반품은 환불 전에 거절한다(주문 취소와 같은 규칙. 환불액에서 빼거나 음수 잔액을 허용하는 건 사람이 정할 정책). 토스 부분 취소 웹훅(`PARTIAL_CANCELED`)은 무시하므로, 토스 환불 뒤 우리 DB가 실패하면 판매자가 다시 눌러야 맞춰진다(같은 멱등키라 돈은 한 번만 나간다).
- **메일은 드물게 한 통 중복될 수 있다**: 발송 태스크는 같은 메시지를 알아보지만, SMTP 서버가 메일을 받은 직후 기록하기 전에 워커가 죽으면 재배달이 한 번 더 보낸다. SMTP에는 멱등 키가 없어서 막을 방법이 없고, 인증 메일이나 안내 메일 한 통 중복은 받아들이는 쪽을 택했다(재발송 스윕이 재시도 중인 메일을 또 보내던 체계적 중복은 막았다).
- **관리자 화면은 목록에 필요한 데이터를 한 번에 읽어 오지 않는다**: Django 관리자 목록 17곳 중 10곳이 행마다 쿼리를 더 보낸다(한 페이지 100행 기준. 카테고리 +4 / 상품, 포인트 이력, 반품, 장바구니 +2 / 주문, 문의, 답변, 반품 항목, 결제 로그 +1). 원인은 `list_select_related`를 쓰지 않은 것과, `Category.__str__`가 부를 때마다 조상 카테고리를 조회하는 것이다(그래서 상품 관리 화면은 결과가 0건이어도 카테고리 수만큼 쿼리가 나간다). 고객이 쓰는 API는 행 수와 무관하게 고쳤고(`shopping/tests/api/test_query_counts.py`), 운영자만 쓰는 이 화면은 남겼다.
- **관리자 결제 화면과 결제 로그 화면의 검색은 동작하지 않는다**: `search_fields`의 `order_id`와 `payment__order_id`가 OneToOne 필드라 무엇을 검색해도 500(`FieldError`)이다. 주문번호(`order__order_number`) 같은 문자열 필드로 바꾸면 된다.
- **장바구니 일괄 담기는 항목마다 상품을 다시 읽는다**: 요청의 상품을 한 번에 읽어 두고도 `_add_or_update_item`이 항목마다 `Product.objects.get`으로 다시 조회한다. 읽어 둔 상품을 넘기면 항목당 쿼리가 하나 준다.
- **같은 장바구니로 동시에 두 번 주문하면 늦은 요청은 주문이 접수됐는데도 400을 받는다**: 주문은 장바구니 행 락과 비활성 검사로 1건만 생기므로 데이터 문제는 아니다. 천천히 다시 보낸 요청은 `OrderCreateSerializer.validate`에서 "장바구니가 비어있습니다."가 나오고, 뷰가 진행 중인 최근 주문을 200으로 반환한다. 두 요청이 모두 이 검사를 통과한 뒤 늦은 쪽이 장바구니 락을 기다리면, 서비스가 "이미 주문이 진행 중이거나 완료된 장바구니입니다."를 던지고 `create_hybrid`가 이를 `ValidationError`로 바꾼다. 뷰의 `except ValidationError` 분기는 "장바구니가 비어있습니다" 문구만 멱등 처리하므로 400이 된다. "이미 주문이 진행 중"도 멱등 처리하도록 적힌 `except OrderServiceError` 분기는 주문 생성에서는 실행되지 않는다. Kotlin 이식([gotoUSA/shopping-kotlin](https://github.com/gotoUSA/shopping-kotlin))에서 같은 조건으로 재현했다(동시 요청 5회 중 5회). 가장 작은 수정은 `except ValidationError` 분기의 문구 검사에 "이미 주문이 진행 중"을 더하는 것이다.
- **`204 No Content` 응답 다섯 곳이 본문을 함께 보낸다**: 장바구니 항목 삭제(수량을 0으로 바꾼 경우 포함) 두 곳, 찜 제거와 비우기, 상품 문의 답변 삭제가 `Response({"message": ...}, status=204)`를 반환한다. 204 응답에는 본문이 없어야 하는데, 개발 서버는 `Content-Length`를 붙여 본문을 그대로 보낸다. OpenAPI 스키마의 엔드포인트를 흐름 순서대로 불러 보니(2026-12-19, 로컬 `runserver`) 답변 삭제 뒤 같은 연결로 보낸 다음 요청이 응답 줄을 읽지 못하고 깨졌다(두 번 재현). 찜 제거 뒤에는 깨지지 않았고 차이의 원인은 확인하지 않았다. gunicorn과 nginx 앞에서도 시험하지 않았다. 메시지를 빼고 `Response(status=204)`만 반환하거나, 메시지가 필요하면 200으로 바꾸면 된다.
- **상품을 사지 않은 사용자도 리뷰를 쓸 수 있다**: `ProductViewSet.create_review`는 같은 상품에 이미 쓴 리뷰가 있는지만 확인한다. 같은 호출 점검에서 산 적 없는 계정으로 리뷰를 보내니 201이었다. 배송 완료된 주문 항목이 있는지 확인하는 조건을 더하면 된다.
- **쿠키 없는 익명 요청이 장바구니를 조회할 때마다 장바구니 행이 하나씩 생긴다**: 비회원 장바구니는 세션 키로 찾고, 없으면 세션과 장바구니를 새로 만든다(`CartViewSet`, `AllowAny`). 쿠키 없이 `GET /api/cart/`를 세 번 보내니 장바구니 행이 셋 생겼다. 세션은 Redis에서 만료되지만 장바구니 행은 DB에 남고, 빈 비회원 장바구니를 지우는 작업은 없다. 쿠키를 받지 않는 크롤러가 부르면 빈 장바구니가 계속 쌓일 수 있다. 조회 때는 만들지 않고 처음 담을 때 만들거나, 오래된 빈 비회원 장바구니를 주기적으로 지우면 된다.
- **관리자용 주문 목록 API는 주문 전체를 집계한 뒤 한 페이지를 자른다**: `OrderViewSet`이 항목 수를 `annotate(item_count=Count("order_items"))`로 붙여서, 관리자가 `GET /api/orders/`를 부르면 LEFT JOIN과 GROUP BY가 LIMIT보다 먼저 돈다. 합성 데이터(주문 20만, 항목 40만)에서 첫 페이지 1초. 항목 수를 상관 서브쿼리로 바꾸고 `created_at` 인덱스를 두면 0.3ms(같은 데이터에서 실험으로 확인). 이 목록을 부르는 화면은 없고(관리 화면은 Django admin) 고객 목록은 자기 주문만 읽어서 그대로 뒀다.
- **Redis가 멈추면 캐시를 쓰지 않는 API까지 500을 반환하고, 헬스 체크는 200이다**: 운영 설정은 전역 속도 제한(익명, 사용자)을 켜 두는데 그 카운터가 Django 캐시(Redis)에 있어서 모든 API 요청이 Redis를 읽는다. Redis 컨테이너를 멈추고 요청을 보내 보니 상품 목록, 주문 목록, 로그인, 웹훅이 전부 500이었고(django_redis는 연결 오류를 그대로 올린다), `/health/`는 Redis를 확인하지 않아 200이었다. 캐시 오류를 무시하게 바꾸면 장애 동안 로그인 제한이 풀리므로 어느 쪽을 택할지는 정책 문제다. 적어도 헬스 체크는 Redis를 확인해야 한다. 개발용 `.env`는 캐시와 Celery 브로커를 같은 DB 0에 두므로 `cache.clear()`는 대기 중인 태스크까지 지운다.
- **카테고리 트리 캐시는 최대 1시간 동안 옛 값을 보여 줄 수 있다**: `/api/categories/tree/`는 결과를 1시간 캐시하고 카테고리와 상품 저장 시그널로 지운다. 옛 트리가 남는 경우가 셋이다. 시그널이 트랜잭션 안에서 불려 커밋 전에 키를 지우는 경우, 커밋 전에 옛 데이터를 읽은 요청이 삭제 뒤에 저장하는 경우(삭제를 `on_commit`으로 옮겨도 남는다), `queryset.update()`가 시그널을 건너뛰는 경우다. 셋 다 재현했다(앞의 둘이 실제 편집에서 날 수 있는 틈은 1ms 남짓이다). 캐시가 아끼는 건 12ms 쿼리 하나라 TTL을 짧게 잡는 게 가장 싸고, 정확해야 하면 버전 키를 쓴다. 테스트 설정은 캐시를 DummyCache로 바꾸므로 CI는 이 동작을 보지 않는다. 트리 값 자체에도 두 가지가 있다. 부모 카테고리를 비활성으로 하면 그 자식들이 최상위로 올라오고, `product_count`는 하위 카테고리의 상품을 세지 않는다(그 카테고리의 상품 목록은 하위까지 보여 준다).
- **카테고리 트리를 두 사람이 동시에 고치면 트리가 깨질 수 있다**: 카테고리는 Django admin(`DraggableMPTTAdmin`)으로만 고치고 API는 읽기 전용이다. django-mptt는 노드를 넣거나 옮길 때 관련 노드의 트리 필드를 읽은 뒤 UPDATE 여러 개를 보내는데, `transaction.atomic`으로만 감싸고 락은 잡지 않는다. django-mptt 문서는 READ COMMITTED에서는 두 트랜잭션의 UPDATE가 섞여 트리가 깨질 수 있으니, 트리를 고치는 작업을 테이블 전체에 하나인 락(예: 전용 행에 `select_for_update()`)으로 줄 세우라고 쓴다. 이 레포에는 그 락이 없다. 코드로만 확인했고 재현하지 않았다. 깨지면 `Category.objects.rebuild()`로 트리 번호를 다시 매긴다. 고치려면 admin의 저장, 삭제, 이동을 그 락 안에서 하면 된다.
- **docker-compose의 `web`은 종료할 때 SIGTERM을 gunicorn에 전달하지 못한다**: `command`가 `sh -c "migrate && collectstatic && gunicorn ..."`이라 컨테이너의 PID 1은 sh(dash)이고 gunicorn은 그 자식이다. dash는 마지막 명령을 exec로 바꾸지 않고 받은 시그널을 자식에게 넘기지 않으며, PID 1이라 처리기가 없는 SIGTERM은 커널이 무시한다. 같은 이미지에서 이 형식을 재현하니 `docker stop`의 SIGTERM이 앱에 전달되지 않고 유예 시간이 끝난 뒤 SIGKILL(종료 코드 137)로 끝났다. 앱을 바로 PID 1로 띄우면 SIGTERM을 받아 0으로 끝났다. 그래서 compose로 내리면 처리 중인 요청이 마무리되지 않고 끊긴다. 마지막 명령 앞에 `exec`를 붙이면 gunicorn이 PID 1이 된다. K8s 매니페스트(`k8s/django-api-deployment.yaml`)는 gunicorn을 배열 `command`로 띄워서 해당하지 않는다.
- **gunicorn이 막 닫은 연결로 nginx가 POST를 보내면 502가 난다**: nginx upstream은 `keepalive 16`만 두고 `keepalive_timeout`이 없어 놀고 있는 연결을 60초(기본값)까지 남기는데, `gunicorn.conf.py`에는 `keepalive`가 없어 gunicorn은 2초(기본값) 뒤에 닫는다. 뒷단이 앞단보다 먼저 닫는 구성이다. nginx는 닫힌 연결을 알아채면 바로 치우므로 대부분은 문제가 없지만, gunicorn이 닫는 순간과 nginx가 그 연결로 요청을 보내는 순간이 겹치면 nginx가 `Connection reset by peer`를 받고, 다시 보내지 않는 POST는 502로 끝난다. 같은 이미지(gunicorn 27.0.1), 같은 `nginx.conf`, 같은 `gunicorn.conf.py`에 본문만 읽는 WSGI 앱을 붙여 nginx와 web만 띄워 측정해 보니, gunicorn은 놀고 있는 연결을 2.00초에 닫았고, 요청 간격을 그 근처(1.996~2.008초)에 몰아 POST 2,400건을 보내자 2건이 502였다. gunicorn을 `--keep-alive 65`로 띄우자 같은 조건 2,400건이 모두 200이었다. 실제 트래픽에서 간격이 이 구간에 몰릴 일은 드물어서 빈도는 이보다 훨씬 낮다. gunicorn `keepalive`를 nginx upstream `keepalive_timeout`보다 길게 두면 된다. K8s도 같은 `gunicorn.conf.py`를 쓰지만 앞단이 Envoy Gateway라 따로 측정하지 않았다.
- **정적 파일 이름에 해시가 없는데 브라우저에는 30일 동안 확인하지 말라고 한다**: nginx `location /static/`은 `expires 30d`와 `Cache-Control "public, immutable"`을 붙인다. `immutable`은 유효 기간 안에는 새로고침해도 서버에 확인하지 않아도 된다는 뜻(RFC 8246)이라, 이름이 그대로인 채 내용이 바뀌면 이미 받은 브라우저는 최대 30일 동안 옛 파일을 쓴다. 이름에 해시를 붙이는 설정(`production.py`의 `STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"`)은 주석 처리돼 있고 `STORAGES`도 지정하지 않았다. 게다가 `STATICFILES_STORAGE`는 Django 5.1에서 없어진 설정이라 주석을 풀어도 효과가 없다(이 레포는 Django 5.2). 정적 파일은 설치한 패키지(Django 관리자, DRF, Swagger UI, django-mptt 등)의 CSS와 JS뿐이라, 패키지를 올린 뒤 이 화면들이 옛 파일과 섞여 깨져 보이는 정도가 영향이다. 설정만 읽었고 재현하지 않았다. `STORAGES["staticfiles"]`에 `ManifestStaticFilesStorage`(또는 WhiteNoise 판)를 지정해 이름에 해시를 붙이면 된다. 그 전까지는 `immutable`을 빼고 기간을 줄인다.
- **API의 `no-store` 헤더는 4xx와 5xx 응답에는 붙지 않는다**: `location /api/`는 `add_header Cache-Control "no-store, no-cache, must-revalidate"`를 쓰는데 `always`가 없다. nginx `add_header`는 200, 201, 204, 206, 301, 302, 303, 304, 307, 308 응답에만 헤더를 붙이고, `always`를 줘야 모든 응답에 붙인다. 그래서 401, 404, 500 같은 API 오류 응답은 이 헤더 없이 나간다. 지금은 nginx 앞에 공유 캐시가 없어서 문제가 된 적은 없다. CDN 같은 캐시를 앞에 두면 이 응답들은 그 캐시의 기본 규칙대로 다뤄진다. `add_header ... always`로 바꾸면 된다.
- **`psycopg-binary`(psycopg 3) 의존성은 설치되지만 쓰이지 않는다**: `pyproject.toml`에 `psycopg2-binary`와 `psycopg-binary>=3.3.2`가 함께 있다. Django 5.2의 PostgreSQL 백엔드는 `psycopg`(3)를 먼저 import하고 실패하면 psycopg2를 쓰는데, `psycopg-binary`는 C 확장만 담은 패키지라 본체인 `psycopg`가 없으면 import되지 않는다. 앱 이미지 안에서 확인하니 `psycopg-binary` 3.3.9와 `psycopg2-binary` 2.9.13은 설치돼 있고 `psycopg`는 없으며, Django의 `is_psycopg3`는 `False`였다. 실제 드라이버는 psycopg2라 동작에는 문제가 없다. psycopg 3을 쓰려면 `psycopg[binary]`로 바꾸고, 아니면 `psycopg-binary`를 빼면 된다(deptry 무시 목록의 항목도 같이).
- **결제 승인 경로에 따라 적립률 기준이 다르다**: 결제 완료 화면(`payment_success` → `confirm_payment_sync`)은 주문 때 저장한 `order.earn_rate_at_order`로 적립하고, 결제 승인 API(`PaymentConfirmView` → `finalize_payment_confirm` → `add_points_after_payment`)의 적립 태스크는 지금 등급 `user.get_earn_rate()`로 적립한다. 주문한 뒤 결제가 확정되기 전에 등급이 바뀌면 API 경로만 바뀐 등급으로 적립된다. 코드로만 확인했고 재현하지 않았다. 적립 태스크도 `order.earn_rate_at_order`를 읽으면 된다.
- **결제를 커밋한 뒤 적립 태스크를 보내기 전에 워커가 죽으면 적립이 빠진다**: `finalize_payment_confirm`은 결제와 주문을 커밋한 다음 `add_points_after_payment.delay`를 부른다. 그 사이에 워커가 죽으면 `acks_late`로 같은 메시지가 다시 오지만, 결제가 이미 `done`이라 "이미 처리된 결제"로 돌아가고 적립 태스크는 다시 나가지 않는다. 주문 생성 쪽에는 처리 안 된 주문을 다시 보내는 스윕이 있지만 적립 쪽에는 없다. 코드로만 확인했고 재현하지 않았다. 적립 태스크는 이미 멱등(주문 행 락 + 적립 이력 확인)이라 여러 번 보내도 안전하므로, 가장 작은 수정은 "이미 처리된 결제" 분기에서도 적립 태스크를 보내는 것이다. 재배달이 오지 않는 경우(발행 자체가 사라진 경우)까지 막으려면 결제 완료인데 적립 이력이 없는 주문을 주기적으로 찾아 다시 보내는 스윕을 둔다(포인트 전액 결제처럼 적립이 0인 주문은 제외).
- **포인트 적립 건별 사용량이 JSON 컬럼**(`PointHistory.metadata.used_amount`): 집계와 인덱스가 안 된다. 사용자당 적립 건이 수천 개가 되면 할당 테이블로 빼야 한다.
- **부하는 상품 목록 하나만 로컬에서 측정했다**: 상품 목록 쿼리를 상관 서브쿼리로 바꾼 커밋(`70c8b17e`)과 그 직전(`a7079439`)을 같은 합성 데이터(상품 2만)에 띄우고, Locust 가상 사용자 10개가 같은 로그인 계정으로 첫 페이지(상품 12개)를 대기 없이 반복 요청했다(항상 요청 10개가 동시에 처리 중, 실제 사용자 10명보다 무거운 부하). 10분 동안 p95는 6.1초에서 170ms로, p99는 6.9초에서 280ms로, 처리량은 초당 2.4건에서 136건으로 바뀌었다(실패 0). 고치기 전에는 동시 요청을 30개로 늘려도 처리량이 그대로라 p95가 20초를 넘었다. PC 한 대에서 부하 발생기, 서버, DB를 개발 설정(`DEBUG=True`)으로 함께 돌린 전후 비교라 절대값은 운영 수치가 아니다. 다른 API와 캐시 효과는 측정하지 않았으므로 "몇 RPS까지 버티나"에는 여전히 답이 없다.
- **백업, 시크릿 관리, 온콜은 코드 밖**: `.env`와 CI 시크릿으로 키를 넘기는 것까지가 이 레포의 범위다. DB 백업 주기, 키 회전, 장애 시 누가 받는지는 정해 둔 게 없다.
- **한 번의 머지가 코드를 떨어뜨렸던 일**: 2025-12-14, 쇼핑몰 브랜치와 결제 복구 브랜치를 합치면서 한쪽의 테스트와 다른 쪽의 코드가 섞여 들어갔다(취소 시 포인트 환불, 회원 등급 스냅샷, 락 순서 고정, 주문 실패 사유가 사라짐). 이 레포의 CI는 만든 날부터 테스트를 끝까지 돈 적이 없어서(2026년 3월부터는 사설 의존성 때문에 설치 단계에서 멈춤) 9개월 뒤에야 발견했고, 사라진 코드는 git에서 되살렸다. 두 브랜치를 오래 벌려 두지 말 것, 그리고 CI가 실패한 채로 두지 말 것. 이 레포에서 배운 가장 비싼 교훈이다.

## 개발 노트

Claude(Anthropic)와 함께 만들었다. 구조 설계, 토스 결제와 웹훅 처리, Celery 구성, 테스트 작성에 AI를 썼고, 무엇을 만들지, 어디까지 만들지, 위의 한계를 어떻게 볼지는 내가 결정했다. 결제 실패 질문에서 시작해 라이브러리를 만들고 출시하고 접기까지의 과정은 [POSTMORTEM](https://github.com/baldurhq/baldur/blob/main/POSTMORTEM.ko.md)에 있다.

2026년 9월에 이 레포를 다시 열어 실제 환경에 붙여 검증했다. 토스 테스트 상점에 실제 결제와 웹훅을 보내고, Celery 워커를 실제로 띄워 동시 주문, 재배달, 워커 강제 종료를 돌리고, API마다 행 수를 바꿔 가며 쿼리 수를 셌다. 찾은 결함은 옛 코드에서 먼저 실패하는 테스트를 쓰고 고쳤고(2026-09-20~26 커밋), 고치지 않은 것은 위 알려진 한계에 이유와 함께 적었다. 2026년 12월에는 OpenAPI 스키마의 엔드포인트 116개 중 103개를 로컬에서 흐름 순서대로 불러 봤다(주문, 결제 요청과 실패, 포인트 결제, 반품 승인과 거절, 남의 자원과 익명 접근, refresh 토큰 재사용). 외부로 나가는 소셜 로그인과 토스 승인, 취소, 설정으로 꺼 둔 메모리 실험용은 뺐다. 5xx는 없었고, 새로 보인 세 가지(204 본문, 리뷰 구매 확인, 익명 장바구니)는 위에 적었다.

## 라이선스

Apache License 2.0: [LICENSE](LICENSE)
