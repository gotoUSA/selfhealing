"""
결제 승인의 금액, 본인 확인과 500 응답 테스트

승인 입구는 둘이다: 결제 승인 API 와 결제 완료 화면(토스가 돌려보내는 주소). 결제창은 브라우저에서 열리므로
고객이 금액을 바꿔 인증할 수 있다. 토스에는 서버에 저장한 금액만 보내고, 인증한 금액과 다르면 토스가 거절한다.
"""

from django.db import OperationalError
from django.urls import reverse

import pytest
from rest_framework import status

from shopping.models.payment import PaymentLog
from shopping.services.payment_service import PaymentConfirmError, PaymentService
from shopping.tests.factories import TossResponseBuilder
from shopping.utils.toss_payment import TossPaymentError

TAMPERED_AMOUNT = 100
INTERNAL_DETAIL = 'connection to server at "db.internal" (10.0.0.5), port 5432 failed'


@pytest.fixture
def toss_window(mocker):
    """결제창에서 인증한 금액과 승인 요청 금액이 같을 때만 승인하는 토스"""

    def _authenticated_for(authenticated_amount):
        def confirm(payment_key, order_id, amount):
            if int(amount) != int(authenticated_amount):
                raise TossPaymentError(code="INVALID_REQUEST", message="잘못된 요청입니다.")
            return TossResponseBuilder.success_response(payment_key=payment_key, order_id=order_id, amount=int(amount))

        return mocker.patch("shopping.utils.toss_payment.TossPaymentClient.confirm_payment", side_effect=confirm)

    return _authenticated_for


def _open_success_page(client, payment, amount):
    return client.get(
        reverse("payment_success"),
        {"paymentKey": "test_key", "orderId": payment.toss_order_id, "amount": str(amount)},
    )


@pytest.mark.django_db
class TestSuccessPageApproval:
    def test_tampered_window_amount_is_not_approved(self, client, user, order, payment, toss_window):
        """결제창 금액을 100원으로 바꿔 인증해도 저장된 금액으로 승인을 요청하므로 결제 완료가 되지 않는다"""
        toss = toss_window(TAMPERED_AMOUNT)
        client.force_login(user)

        response = _open_success_page(client, payment, TAMPERED_AMOUNT)

        assert "shopping/payment_fail.html" in [t.name for t in response.templates]
        assert int(toss.call_args.kwargs["amount"]) == int(payment.amount)
        payment.refresh_from_db()
        order.refresh_from_db()
        assert payment.is_paid is False
        assert order.status == "confirmed"

    def test_other_users_payment_is_not_approved(self, client, user_factory, order, payment, toss_window):
        """다른 사람이 남의 주문번호로 돌아와도 승인하지 않고 포인트도 적립하지 않는다"""
        toss = toss_window(payment.amount)
        other = user_factory()
        points_before = other.points
        client.force_login(other)

        _open_success_page(client, payment, int(payment.amount))

        toss.assert_not_called()
        order.refresh_from_db()
        other.refresh_from_db()
        assert order.status == "confirmed"
        assert other.points == points_before

    def test_customer_who_paid_the_full_amount_is_approved(self, client, user, order, payment, toss_window):
        toss_window(payment.amount)
        client.force_login(user)

        response = _open_success_page(client, payment, int(payment.amount))

        assert "shopping/payment_success.html" in [t.name for t in response.templates]
        order.refresh_from_db()
        assert order.status == "paid"


@pytest.mark.django_db
class TestApprovalServiceChecksOwner:
    """본인 확인은 입구가 아니라 승인 함수에 있다 — 새 입구가 생겨도 빠지지 않는다"""

    @pytest.mark.parametrize("approve", ["confirm_payment_sync", "confirm_payment_async"])
    def test_other_user_is_refused(self, approve, user_factory, payment, toss_window):
        toss = toss_window(payment.amount)

        with pytest.raises(PaymentConfirmError):
            getattr(PaymentService, approve)(
                payment=payment, payment_key="test_key", order_id=payment.order_id, user=user_factory()
            )

        toss.assert_not_called()
        payment.refresh_from_db()
        assert payment.status == "ready"


@pytest.mark.django_db
class TestUnexpectedErrorResponse:
    """예상하지 못한 오류의 내용은 서버 로그에만 남고 응답에는 나가지 않는다"""

    @pytest.mark.parametrize(
        "url, service_method",
        [
            ("/api/payments/confirm/", "confirm_payment_async"),
            ("/api/payments/cancel/", "cancel_payment"),
            ("/api/payments/fail/", "fail_from_payment_window"),
            ("/api/payments/points-only/", "complete_points_only_payment"),
        ],
    )
    def test_internal_detail_is_not_sent(self, url, service_method, authenticated_client, order, payment, mocker):
        body = {
            "/api/payments/confirm/": {"order_id": order.id, "payment_key": "k", "amount": int(payment.amount)},
            "/api/payments/cancel/": {"payment_id": payment.id, "cancel_reason": "단순 변심"},
            "/api/payments/fail/": {"code": "X", "message": "실패", "order_id": payment.toss_order_id},
            "/api/payments/points-only/": {"order_id": order.id},
        }[url]
        if service_method == "complete_points_only_payment":
            order.used_points = int(order.total_amount)
            order.final_amount = 0
            order.save(update_fields=["used_points", "final_amount"])
        mocker.patch.object(PaymentService, service_method, side_effect=OperationalError(INTERNAL_DETAIL))
        logger = mocker.patch("shopping.views.payment_views.logger")

        response = authenticated_client.post(url, body, format="json")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "db.internal" not in response.content.decode()
        assert "5432" not in response.content.decode()
        assert response.data["error"]
        assert response.data["message"]
        assert logger.exception.called or INTERNAL_DETAIL in str(logger.error.call_args)

    def test_confirm_keeps_the_detail_in_the_payment_log(self, authenticated_client, order, payment, mocker):
        mocker.patch.object(PaymentService, "confirm_payment_async", side_effect=OperationalError(INTERNAL_DETAIL))

        authenticated_client.post(
            "/api/payments/confirm/",
            {"order_id": order.id, "payment_key": "k", "amount": int(payment.amount)},
            format="json",
        )

        log = PaymentLog.objects.get(payment=payment, log_type="error")
        assert log.data["error"] == INTERNAL_DETAIL
