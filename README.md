# Django 쇼핑몰 API

[![Django CI](https://github.com/gotoUSA/selfhealing/actions/workflows/django-ci.yml/badge.svg)](https://github.com/gotoUSA/selfhealing/actions/workflows/django-ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-5.2-092E20?logo=django&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15-316192?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![Celery](https://img.shields.io/badge/Celery-5.5-37814A?logo=celery&logoColor=white)

토스페이먼츠 결제, JWT와 소셜 로그인, 포인트, 비동기 주문 처리가 있는 Django REST API. 2025년 8월부터 12월까지 만든 개인 프로젝트다. 레포 이름이 `selfhealing`인 이유는 [결제 복구 계층에 대해](#결제-복구-계층에-대해)에 적었다.

2026년 12월에 [상담 에이전트](https://github.com/gotoUSA/shopping-agent)와 함께 AWS EC2 한 대에 배포해 서버 강제 재부팅, 워커 종료, DB 삭제 뒤 복구를 실험하고 내렸다([구성과 결과](https://github.com/gotoUSA/shopping-agent#배포와-고장-실험)).

---

## 설계 결정

결정마다 풀려던 문제, 비교한 다른 방법, 감수한 것을 적었다. 비교에는 나중에 측정하고 정리한 것도 있다. 누가 무엇을 했는지는 [개발 노트](#개발-노트)에 적었다.

**1. 결제 승인을 트랜잭션 밖 Celery 작업으로 옮겼다**
- 문제: 결제사 응답을 기다리는 동안 DB 락을 잡고 있어, 응답이 8초 늦으면 같은 결제의 중복 요청이 5초 가까이 기다렸다. 지금은 0.05초에 거절한다([측정](docs/measurements/payment-confirm.ko.md)).
- 다른 방법: `nowait`는 중복 요청만 바로 거절할 뿐 첫 요청이 락과 DB 연결을 계속 잡는다. 서킷 브레이커는 붙여서 재 보니 토스가 5분간 느릴 때 들어온 결제 60건 중 47건이 실패해 넣지 않았다(없을 때 0건, mock 토스로 각 1회, [기록](https://github.com/gotoUSA/shopping-agent/blob/master/docs/drills/B6_local.md)).
- 감수한 것: 승인 결과를 바로 주지 못해 화면에서 결제 상태를 다시 확인해야 한다. 응답을 못 받은 승인은 30초 뒤 토스에 조회해 정하는데, 그때도 토스가 처리 중이면 되돌린 뒤에 승인될 수 있다.

**2. 주문의 상품 행을 상품 ID 순으로 잠근다**
- 문제: 두 주문이 같은 상품들을 반대 순서로 잠그면 데드락이 났다. 같은 조건으로 20번씩 돌려 데드락이 9번에서 0번으로 줄었다([측정](docs/measurements/order-deadlock.ko.md)).
- 다른 방법: 재시도에 맡기면 결국 성공하지만 주문 확정이 약 11초 늦어진다. 주문 전체를 락 하나로 묶으면 겹치는 상품이 없는 주문까지 기다린다(측정하지 않고 구조로 비교).
- 감수한 것: 상품 행을 잠그는 코드가 모두 같은 순서를 지켜야 한다. 교환과 환불은 그렇지 않아서, 교환과 주문을 동시에 10번 돌려 보니 6번 데드락이 났다(로컬). 같은 순서로 고쳤고 테스트로 확인한다(`shopping/tests/integration/test_return_concurrency.py`).

**3. 상품 목록의 집계를 JOIN에서 상관 서브쿼리로 바꿨다**
- 문제: 리뷰와 찜을 함께 JOIN해 행이 64만 개로 불어났고, 같은 상품이 두 번 나왔다. 요청 하나가 1.3초에서 36ms가 됐다([측정](docs/measurements/product-list-query.ko.md)).
- 다른 방법: `distinct()`는 찜 여부 값이 다른 두 행을 그대로 남긴다. 캐시는 미스 때 여전히 느리고 무효화할 곳만 늘어난다.
- 감수한 것: 상품 카드를 그리는 곳은 모두 같은 쿼리 함수를 써야 한다. 행 수를 바꿔도 쿼리 수가 같은지 테스트로 확인한다.

**4. 별도 outbox 테이블 없이 주문 행으로 유실된 작업을 다시 발행한다**
- 문제: 주문을 커밋한 뒤 Celery 발행이 실패하면 주문이 `pending`에 영원히 남았다.
- 다른 방법: outbox 테이블이 일반적이지만, 다시 발행하는 데 필요한 값이 주문 행에 이미 다 있다. `pending`이면서 항목이 0개인 주문이 아직 처리되지 않은 메시지다.
- 감수한 것: 2분마다 5분 지난 주문을 찾는 방식이라 복구가 최대 7분쯤 늦다. 주문 생성에만 맞는 방법이라, 적립 작업이 유실되는 경우는 막지 못한다.

**5. 웹훅 본문을 믿지 않고 결제 조회 API로 다시 확인한다**
- 문제: 웹훅 주소는 누구나 부를 수 있어, 본문만 보고 처리하면 위조된 결제 완료를 받아들인다.
- 다른 방법: 서명 검증이 흔한 방법이지만 토스는 결제 웹훅에 서명을 제공하지 않는다.
- 감수한 것: 웹훅마다 조회가 한 번 늘어난다. 조회가 5초를 넘으면 500을 반환해 토스가 다시 보내게 한다.

## 코드를 보러 오셨다면

파일 200개를 다 읽을 필요는 없다. 아래만 보면 된다. 처리 순서와 고치기 전의 결함은 [docs/code-guide.ko.md](docs/code-guide.ko.md)에 자세히 적었다.

| 주제 | 위치 | 한 줄 |
|---|---|---|
| 재고 차감 동시성 | `shopping/services/order_service.py` `_create_order_items_and_decrease_stock` | 행 락을 잡은 채 재고를 검사하고 `F("stock") - qty`로 차감. 재고 1개에 스레드 N개 → 성공 정확히 1 (`tests/integration/test_order_concurrency.py`) |
| 웹훅 진위와 멱등성 | `shopping/webhooks/toss_webhook_view.py`, `shopping/services/toss_webhook_service.py` | Redis 키는 빠른 필터, 실제 보장은 Payment 행 락과 `is_paid` 검사. 승인 응답과 웹훅의 순서가 뒤바뀌어도 한 번만 처리 (`test_confirm_webhook_race.py`) |
| 결제 승인 | `shopping/services/payment_service.py` `confirm_payment_sync`, `confirm_payment_async` | 락을 잡은 채 토스를 부르는 버전과 커밋 뒤 Celery로 넘기는 버전이 같은 파일에 있다. 승인 API는 async를 쓴다 |
| 주문 생성과 발행 시점 | `shopping/services/order_service.py` `create_order_hybrid` | 주문 한 행만 저장하고 커밋 뒤에 발행. 재고와 포인트는 워커가 처리하고, 두 번 받아도 한 번만 처리 (`shopping/tests/tasks/test_order_republish.py`) |
| Celery 재시도와 결제 대사 | `shopping/tasks/payment_tasks.py` `call_toss_confirm_api` | 토스 오류 코드별로 재시도를 나누고, 끝까지 응답이 없으면 조회로 확인. 외부 API 큐는 전용 워커가 처리(토스 15초 지연 중 주문 확정 8.8초 → 0.07초) |
| 두 번 배달돼도 한 번 | `shopping/tasks/point_tasks.py`, `shopping/tasks/email_tasks.py` | 적립은 주문 행 락과 유니크 제약으로 한 번만. 워커를 죽여 재배달시키는 실험으로 확인. 메일은 예외로, SMTP 서버가 받은 직후 워커가 죽으면 한 통 더 갈 수 있다 (`shopping/tests/tasks/test_task_at_least_once.py`) |
| 주문 취소와 반품 | `shopping/services/order_service.py` `cancel_order`, `payment_service.py` `cancel_payment` | 다섯 번 동시에 눌러도 한 번만 취소. 반품은 포인트와 카드로 낸 비율대로 나눠 환불하고, 여러 번 나눠 반품해도 합이 맞다 (`shopping/tests/api/order/test_order_cancel_paths.py`) |
| 포인트 | `shopping/services/point_service.py` `use_points_fifo`, `refund_used_points`, `expire_points` | 만료 임박 순으로 쓰고, 환불하면 원래 만료일로 되돌린다. 주문하고 취소하면 만료일이 사라지던 결함을 막는다 (`shopping/tests/api/point/test_point_ledger_paths.py`) |
| DB 제약 | `shopping/models/payment.py`, `shopping/models/point.py`, `shopping/models/cart.py` | 주문당 결제 하나, 주문당 구매 적립 한 번, 회원당 활성 장바구니 하나를 DB 제약으로 보장. 주문 상품에는 주문 당시 상품명과 가격을 따로 저장(`shopping/models/order.py`) |
| 상품 카드 쿼리 | `shopping/services/product_query_service.py` `product_card_queryset` | 목록, 장바구니, 주문 상세가 같은 쿼리를 쓴다 (`shopping/tests/api/test_query_counts.py`) |
| 결제 복구 계층(라이브러리의 원형) | `shopping/services/payment_recovery_service.py` | **결제 흐름에는 연결되지 않은** 원형 기록. 실제 복구는 `payment_tasks.py`의 재시도와 대사 스윕이 한다 |

위 코드의 한계는 [알려진 한계](#알려진-한계)에 적었다.

## 기능

- **인증**: JWT(access 30분 / refresh 7일, 회전 + 블랙리스트), 소셜 로그인(구글, 카카오, 네이버 OAuth 코드 경로, 응답을 하나로 정규화. 실계정 로그인 확인은 구글과 네이버, 카카오 앱은 정지 상태라 모킹 테스트로만 검증), 이메일 인증, 비밀번호 재설정
- **결제**: 토스페이먼츠 연동(카드/계좌/가상계좌. 가상계좌는 발급, 입금 대기, 입금 완료, 기한 만료, 입금 취소), 결제 조회 API로 진위를 확인하는 웹훅(`PAYMENT_STATUS_CHANGED`, `DEPOSIT_CALLBACK`), 멱등성 키, 결제 취소와 환불, 포인트 전액 결제
- **상품**: 계층형 카테고리(MPTT), 다중 이미지, 리뷰, 상품 문의(Q&A), 판매자 프로필
- **장바구니, 찜**: 재고 검증, 위시리스트
- **주문, 반품**: 주문 생성(동기/비동기 두 경로), 취소 시 재고와 판매량 복구, 미결제 주문은 30분(`ORDER_PAYMENT_TIMEOUT_MINUTES`) 뒤 자동 취소와 재고 반환, 반품 요청
- **포인트**: 등급별 적립률, FIFO 사용과 만료, 만료 예정 알림
- **비동기**: Celery 큐 6개(`external_api`, `payment_critical`, `order_processing`, `points`, `notifications`, `default`)와 워커 2종(외부 API 전용 / 나머지), Beat 스케줄(포인트 만료, 미결제 주문 만료, 미인증 계정 정리, 고아 주문 감지 등)
- **운영**: OpenAPI(drf-spectacular, 엔드포인트 116개), Prometheus 메트릭, Docker Compose(Grafana 스택 포함), Locust 부하 테스트(`load_tests/`), 카오스 주입(`shopping/chaos/`: 결제 승인 뒤 부분 실패, PG 승인 후 DB 실패 같은 고장을 일부러 만들어 복구 경로를 시험)

## 구조

```
shopping/
├── models/        # User, Product, Category, Cart, Order, Payment, PointHistory, Return, ... (22개)
├── services/      # 비즈니스 로직 (order, payment, toss_webhook, point, cart, return, social_auth, token, ...)
├── views/         # DRF 뷰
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
pytest shopping/tests/integration/test_order_concurrency.py shopping/tests/integration/test_return_concurrency.py shopping/tests/integration/test_confirm_webhook_race.py -m concurrency -n 0 --no-cov
```

```
shopping/tests/
├── api/            # 엔드포인트
├── unit/           # 모델, 서비스, 시리얼라이저
├── schema/         # 성공 응답을 OpenAPI 문서와 대조(엔드포인트 116개 중 100개), 상태 기반 워크플로, 퍼즈
├── integration/    # 동시성 불변식, 상태 전이
├── tasks/          # Celery 태스크
├── commands/       # management command
└── admin/          # Django Admin
```

기본 `pytest`는 무거운 마커(`concurrency`, `load_test`, `heavy`, `flaky` 등)를 뺀다(`pyproject.toml`의 `addopts` 참고). `tests/hybrid/`와 `tests/integration/`은 Redis/Kafka/OTEL 같은 실제 인프라가 필요하고, 일부는 아래 결제 복구 라이브러리가 설치된 환경에서만 수집된다.

## 결제 복구 계층에 대해

**이 레포 이름이 `selfhealing`인 이유**: 결제 흐름을 만들다가 "결제가 실패하면 이 주문은 어떻게 되나"를 파기 시작했고, 그 답(서킷 브레이커, 재시도, 실패 요청 보관과 재실행)을 이 레포 안에서 직접 구현했다. 2025년 12월 그 계층을 독립 패키지로 떼어 냈고(따로따로 있던 것들을 합치면 제품이 되겠다고 봤다), 2026년 3월 별도 레포로 옮긴 뒤 [baldurhq/baldur](https://github.com/baldurhq/baldur)가 됐다. 이 레포에는 쇼핑몰과, 라이브러리가 되기 전의 결제 복구 코드(`shopping/services/payment_recovery_service.py`, 첫 커밋 2025-12-08)가 남아 있다.

이 레포는 원래 결제 복구 라이브러리(서킷 브레이커, DLQ, 재실행, 감사)를 `selfhealing`이라는 이름의 pip 패키지로 붙여 썼다. 그 패키지는 이 레포에서 추출된 뒤 `baldur`로 개명됐고, 여기 남은 통합 코드는 개명 전 API를 쓴다. 그래서:

- 라이브러리는 **선택 의존성**이다. `myproject/settings/base.py`의 `SELFHEALING_AVAILABLE`이 설치 여부를 보고 앱, 예외 핸들러, URL, Beat 스케줄을 붙이거나 뺀다. 없어도 쇼핑몰은 그대로 동작한다.
- 그 계층이 어떻게 생겼는지는 `shopping/services/payment_recovery_service.py`, `shopping/tasks/payment_recovery_tasks.py`, `shopping/handlers/replay_handlers.py`에서 볼 수 있다. 완성본은 [baldurhq/baldur](https://github.com/baldurhq/baldur).

## 알려진 한계

결제와 데이터에 영향이 큰 것만 추렸다. 관리자 화면, 캐시, 배포 설정까지 포함한 전체 29개의 원인과 고치는 방법은 [docs/known-limitations.ko.md](docs/known-limitations.ko.md)에 있다.

**남아 있는 것**

- **결제 취소는 PG 취소 성공 뒤 DB 갱신이 실패할 수 있다**: 취소 API를 트랜잭션 안에서 부르기 때문이다. 예상 밖의 DB 오류가 나면 토스는 취소, 우리는 `paid`로 남고, 뒤이어 오는 토스 취소 웹훅이 맞춘다. 근본 해결은 외부 호출 결과를 먼저 기록하는 outbox 테이블인데, 이벤트 테이블을 새로 들이는 설계 변경이라 이 레포에서는 하지 않았다.
- **데드락 가능성이 두 곳에 남아 있다**: 테스트 결제 페이지의 동기 승인 중에 주문을 취소하는 경우(결제 행과 주문 행)와, 한 회원의 환불과 포인트를 쓴 새 주문이 같은 상품으로 겹치는 경우(회원 행과 상품 행)다. 둘 다 코드로만 확인했고 재현하지 않았다. 환불에서 상품을 먼저 잠그면 토스 응답을 기다리는 동안 상품 락까지 잡게 되므로, 토스 호출을 트랜잭션 밖으로 옮기는 것이 먼저다.
- **적립 포인트가 맞지 않는 경우가 셋 있다**: ① 결제를 커밋한 뒤 적립 태스크를 보내기 전에 워커가 죽으면 적립이 빠진다. ② 결제 전에 회원 등급이 바뀌면 승인 경로에 따라 적립률이 다르다. ③ 고객이 이미 쓴 적립 포인트는 토스 취소 웹훅이 와도 회수하지 못하고 로그로 남긴다. ①과 ②는 코드로만 확인했고, 적립 태스크를 다시 보내고 주문 때 저장한 적립률을 읽으면 된다. ③은 음수 잔액이나 청구를 허용할지 정해야 하는 정책 문제다.
- **Redis가 멈추면 캐시를 쓰지 않는 API까지 500을 반환하고, 헬스 체크는 200이다**: 전역 속도 제한 카운터가 Redis에 있기 때문이다(Redis 컨테이너를 멈춰 확인). 캐시 오류를 무시하면 장애 동안 로그인 제한이 풀리므로 어느 쪽을 택할지는 정책 문제이고, 헬스 체크는 Redis도 확인해야 한다.
- **부하는 상품 목록 하나만 로컬에서 측정했다**: 상품 2만 개, 동시 요청 10개로 10분 동안 p95 6.1초 → 170ms, p99 6.9초 → 280ms, 처리량 초당 2.4건 → 136건. PC 한 대에서 개발 설정으로 잰 전후 비교라 운영 수치가 아니고, 다른 API는 측정하지 않았다.

**고쳤고, 배운 것**

- **결제 웹훅이 9개월 동안 토스의 실제 규격과 달랐다**: 토스에 없는 서명과 이벤트 이름을 구현했고, 같은 가정으로 쓴 테스트가 통과해서 몰랐다. 토스 문서와 대조하면서 가상계좌 발급을 결제 완료로 처리하던 것도 찾았다. 계약 테스트는 코드가 아니라 공식 문서를 보고 써야 한다.
- **머지 한 번으로 코드가 사라졌다**: 취소 시 포인트 환불, 락 순서 고정 같은 코드가 빠졌는데, CI가 테스트를 끝까지 돈 적이 없어 9개월 뒤에야 발견해 git에서 되살렸다. 브랜치를 오래 벌려 두지 않고, CI가 실패한 채로 두지 않는다.

## 개발 노트

설계안 선택과 검증 방법은 내가 정했고, 분석과 코드 작성에는 Claude를 썼다. 내 판단으로 결과가 바뀐 예는 셋이다.

- **입금 전 주문 취소**: 가상계좌 입금을 기다리는 주문은 취소를 막고 한계로 적어 둔 상태였다. 그대로 두면 안 된다고 보고 다시 따져 물었고, 토스 계좌를 먼저 닫은 뒤 취소하도록 고쳤다.
- **실제 웹훅 확인**: 테스트 통과로 끝내지 않고, 토스 테스트 환경에서 실제 웹훅까지 받아 확인하게 했다.
- **서킷 브레이커를 넣지 않음**: 붙여 보기로 정하고 mock 토스로 재 보니, 토스가 느린 동안 들어온 결제 60건 중 47건이 실패해 넣지 않았다.

결제 실패 질문에서 시작해 라이브러리를 만들고 출시하고 접기까지의 과정은 [POSTMORTEM](https://github.com/baldurhq/baldur/blob/main/POSTMORTEM.ko.md)에 있다.

2026년 9월에 이 레포를 다시 열어 실제 환경에 붙여 검증했다. 토스 테스트 상점에 실제 결제와 웹훅을 보내고, Celery 워커를 실제로 띄워 동시 주문, 재배달, 워커 강제 종료를 돌리고, API마다 행 수를 바꿔 가며 쿼리 수를 셌다. 찾은 결함은 옛 코드에서 먼저 실패하는 테스트를 쓰고 고쳤고(2026-09-20~26 커밋), 고치지 않은 것은 [알려진 한계 문서](docs/known-limitations.ko.md)에 이유와 함께 적었다. 2026년 12월에는 OpenAPI 스키마의 엔드포인트 116개 중 103개를 로컬에서 흐름 순서대로 불러 봤다(주문, 결제 요청과 실패, 포인트 결제, 반품 승인과 거절, 남의 자원과 익명 접근, refresh 토큰 재사용). 외부로 나가는 소셜 로그인과 토스 승인, 취소, 설정으로 꺼 둔 메모리 실험용은 뺐다. 5xx는 없었고, 새로 보인 세 가지 중 리뷰 구매 확인과 익명 장바구니는 알려진 한계 문서에 적었다. 이어서 성공 응답을 OpenAPI 문서와 대조하는 테스트(`shopping/tests/schema/contract/test_response_conformance.py`)를 더했다. 문서와 다르던 곳 중 문서 선언이 틀린 곳은 문서를 고쳤고, 응답이 틀린 곳(204에 담던 본문, 비회원 장바구니에서 빠지던 사용자 키, 숫자로 나가던 반품 금액, 일부만 반환하던 답변 수정 응답)은 응답을 고쳤다.

## 라이선스

Apache License 2.0: [LICENSE](LICENSE)
