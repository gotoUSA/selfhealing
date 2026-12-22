"""토스 결제 승인 호출의 서킷 브레이커 (TOSS_CONFIRM_CIRCUIT_BREAKER_ENABLED)

실제 baldur 와 실제 HTTP 를 쓴다. 토스는 이 파일의 가짜 서버이고, 실제 토스로는 돌리지 않는다.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from celery.exceptions import Retry

from shopping.models.payment import Payment
from shopping.tasks.payment_tasks import call_toss_confirm_api
from shopping.utils import toss_payment
from shopping.utils.toss_payment import TossPaymentClient, TossPaymentError

OPENS_AFTER = 5  # Baldur 기본값: 연속 실패 5번
DONE = (200, {"status": "DONE"})
CARD_REFUSED = (400, {"code": "REJECT_CARD_PAYMENT", "message": "한도초과 혹은 잔액부족으로 결제에 실패했습니다."})
TOO_MANY = (429, {"code": "TOO_MANY_REQUESTS", "message": "요청이 너무 많습니다."})
SERVER_ERROR = (500, {"code": "FAILED_INTERNAL_SYSTEM_PROCESSING", "message": "내부 시스템 처리 작업이 실패했습니다."})
GATEWAY_TIMEOUT = (504, {"code": "SOME_GATEWAY_ERROR", "message": "게이트웨이 오류"})
NO_ANSWER = None  # 답 없이 연결을 끊는다


@pytest.fixture
def toss(settings):
    """answer 를 돌려주고 calls 를 세는 가짜 토스"""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            server.calls += 1
            if server.answer is NO_ANSWER:
                return
            status, body = server.answer
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            """결제 조회: 이 토스는 아무 결제도 모른다"""
            data = json.dumps({"code": "NOT_FOUND_PAYMENT", "message": "존재하지 않는 결제 정보 입니다."}).encode()
            self.send_response(404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.calls, server.answer = 0, DONE
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings.TOSS_BASE_URL = f"http://127.0.0.1:{server.server_address[1]}"
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def breaker_on(settings):
    settings.TOSS_CONFIRM_CIRCUIT_BREAKER_ENABLED = True


def confirm():
    return TossPaymentClient().confirm_payment(payment_key="k", order_id="ORDER_000001", amount=1000)


def confirm_error():
    with pytest.raises(TossPaymentError) as raised:
        confirm()
    return raised.value.to_dict()


def breaker_state():
    import baldur

    return baldur.get_circuit_breaker_service().get_state(toss_payment.TOSS_CONFIRM_BREAKER_NAME)


@pytest.mark.parametrize("answer", [CARD_REFUSED, TOO_MANY], ids=["card_refused", "429"])
def test_refusals_never_open_the_breaker(toss, breaker_on, answer):
    """토스가 답한 4xx 는 장애가 아니다 — 20번 이어져도 다음 결제는 토스로 나간다"""
    toss.answer = answer
    for _ in range(20):
        assert confirm_error() == {**answer[1], "status_code": answer[0]}
    assert toss.calls == 20
    assert breaker_state() == "closed"

    toss.answer = DONE
    assert confirm() == DONE[1]


@pytest.mark.parametrize("answer", [NO_ANSWER, SERVER_ERROR, GATEWAY_TIMEOUT], ids=["no_answer", "500", "504"])
def test_outage_opens_the_breaker_and_blocked_calls_are_network_errors(toss, breaker_on, answer):
    """응답 없음과 5xx 는 5번이면 열린다. 그 뒤는 토스를 부르지 않고 호출자가 아는 NETWORK_ERROR 로 끝난다"""
    toss.answer = answer
    for _ in range(OPENS_AFTER):
        confirm_error()
    assert toss.calls == OPENS_AFTER
    assert breaker_state() == "open"

    toss.answer = DONE
    blocked = confirm_error()
    assert (blocked["code"], blocked["status_code"]) == ("NETWORK_ERROR", 500)
    assert toss.calls == OPENS_AFTER


@pytest.mark.parametrize("answer", [NO_ANSWER, SERVER_ERROR, GATEWAY_TIMEOUT, CARD_REFUSED, TOO_MANY])
def test_errors_are_the_same_with_and_without_the_breaker(toss, settings, answer):
    toss.answer = answer
    settings.TOSS_CONFIRM_CIRCUIT_BREAKER_ENABLED = False
    without = confirm_error()
    settings.TOSS_CONFIRM_CIRCUIT_BREAKER_ENABLED = True
    assert confirm_error() == without


def test_off_never_blocks_and_never_loads_baldur(toss, settings, monkeypatch):
    """끄면 지금과 같다: 장애가 이어져도 매번 토스를 부르고, baldur 가 없어도 돈다"""
    settings.TOSS_CONFIRM_CIRCUIT_BREAKER_ENABLED = False
    monkeypatch.setitem(sys.modules, "baldur", None)  # import baldur 가 ImportError
    toss.answer = NO_ANSWER
    for _ in range(OPENS_AFTER * 2):
        assert confirm_error()["code"] == "NETWORK_ERROR"
    assert toss.calls == OPENS_AFTER * 2


def test_failed_calls_are_not_retried_or_parked(toss, breaker_on, monkeypatch):
    """Baldur 의 재시도와 DLQ 는 환경변수로 켜도 이 호출에는 적용되지 않는다"""
    import baldur
    from baldur.settings.protect import reset_protect_settings

    monkeypatch.setenv("BALDUR_PROTECT_DEFAULT_RETRY", "true")
    monkeypatch.setenv("BALDUR_PROTECT_DEFAULT_DLQ", "true")
    reset_protect_settings()
    seen = []
    real = baldur.protect
    monkeypatch.setattr(baldur, "protect", lambda *a, **k: seen.append(k) or real(*a, **k))
    try:
        toss.answer = NO_ANSWER
        confirm_error()
    finally:
        monkeypatch.undo()
        reset_protect_settings()
    assert toss.calls == 1
    assert (seen[0]["retry"], seen[0]["dlq"]) == (False, False)


@pytest.mark.django_db(transaction=True)
def test_blocked_payment_goes_through_retry_and_rollback(toss, breaker_on, product, order):
    """막힌 결제는 진행 중으로 남지 않는다: 기존 재시도를 다 쓰면 토스에 조회한 뒤 롤백으로 끝나고 재고가 돌아온다"""
    payment = Payment.objects.create(
        order=order, toss_order_id=str(order.id), amount=order.final_amount, status="in_progress", payment_key="k_blocked"
    )
    toss.answer = NO_ANSWER
    for _ in range(OPENS_AFTER):
        confirm_error()
    product.refresh_from_db()
    stock, quantity = product.stock, sum(i.quantity for i in order.order_items.filter(product=product))

    # 시도마다 실제 태스크를 돌린다. 재시도가 남았으면 Retry, 다 썼으면 원래 오류로 끝난다
    for attempt in range(call_toss_confirm_api.max_retries + 1):
        payment.refresh_from_db()
        assert payment.status == "in_progress"
        last = call_toss_confirm_api.max_retries == attempt
        with pytest.raises(TossPaymentError if last else Retry):
            call_toss_confirm_api.apply(args=[payment.payment_key, order.id, int(payment.amount)], retries=attempt)

    assert toss.calls == OPENS_AFTER  # 네 번 모두 막혔다
    payment.refresh_from_db()
    order.refresh_from_db()
    product.refresh_from_db()
    assert (payment.status, order.status) == ("aborted", "payment_failed")
    assert quantity > 0 and product.stock == stock + quantity
    assert payment.logs.filter(log_type="error").count() == call_toss_confirm_api.max_retries + 1
