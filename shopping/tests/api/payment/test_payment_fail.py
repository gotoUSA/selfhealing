"""결제 실패 처리 테스트"""

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

import pytest
from rest_framework import status

from shopping.models.order import Order
from shopping.models.payment import Payment, PaymentLog
from shopping.services.payment_service import PaymentService
from shopping.tasks.payment_tasks import detect_orphaned_orders, rollback_payment_failure
from shopping.tests.factories import (
    OrderFactory,
    OrderItemFactory,
    PaymentFactory,
    TossResponseBuilder,
)


@pytest.mark.django_db
class TestPaymentFailNormalCase:
    """정상 케이스"""

    def test_user_cancel_payment(self, authenticated_client, payment):
        """사용자 취소 (USER_CANCEL) - 가장 일반적인 케이스"""
        # Arrange
        request_data = {
            "code": "USER_CANCEL",
            "message": "사용자가 결제를 취소했습니다",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert - HTTP 응답
        assert response.status_code == status.HTTP_200_OK
        assert "결제 실패가 처리되었습니다" in response.data["message"]

        # Assert - Payment 상태 변경
        payment.refresh_from_db()
        assert payment.status == "aborted"
        assert "USER_CANCEL" in payment.fail_reason
        assert "사용자가 결제를 취소했습니다" in payment.fail_reason

    def test_timeout_payment(self, authenticated_client, payment):
        """시간 초과 (TIMEOUT)"""
        # Arrange
        request_data = {
            "code": "TIMEOUT",
            "message": "결제 시간이 초과되었습니다",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"
        assert "TIMEOUT" in payment.fail_reason

    def test_invalid_card_expiration(self, authenticated_client, payment):
        """카드 유효기간 오류"""
        # Arrange
        request_data = {
            "code": "INVALID_CARD_EXPIRATION",
            "message": "카드 유효기간이 올바르지 않습니다",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"
        assert "INVALID_CARD_EXPIRATION" in payment.fail_reason

    def test_exceed_daily_limit(self, authenticated_client, payment):
        """일일 한도 초과"""
        # Arrange
        request_data = {
            "code": "EXCEED_MAX_DAILY_PAYMENT_COUNT",
            "message": "일일 결제 한도를 초과했습니다",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"
        assert "EXCEED_MAX_DAILY_PAYMENT_COUNT" in payment.fail_reason

    def test_provider_error(self, authenticated_client, payment):
        """결제 승인 실패"""
        # Arrange
        request_data = {
            "code": "PROVIDER_ERROR",
            "message": "결제 승인에 실패했습니다",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"
        assert "PROVIDER_ERROR" in payment.fail_reason

    def test_payment_status_changed_to_aborted(self, authenticated_client, payment):
        """Payment 상태 변경 (ready → aborted)"""
        # Arrange
        assert payment.status == "ready"

        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"

    def test_order_status_remains_pending(self, authenticated_client, payment):
        """주문 상태는 confirmed 유지"""
        # Arrange
        order = payment.order
        assert order.status == "confirmed"

        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        order.refresh_from_db()
        assert order.status == "confirmed"  # 주문 상태는 변경되지 않음

    def test_fail_log_created(self, authenticated_client, payment):
        """실패 로그 기록 확인"""
        # Arrange
        initial_log_count = PaymentLog.objects.filter(payment=payment).count()

        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        # 로그 생성 확인
        logs = PaymentLog.objects.filter(payment=payment, log_type="error")
        assert logs.exists()

        log = logs.first()
        assert "결제 실패" in log.message
        assert log.data["code"] == "USER_CANCEL"
        assert log.data["message"] == "결제 취소"

        # 로그 개수 증가 확인
        final_log_count = PaymentLog.objects.filter(payment=payment).count()
        assert final_log_count > initial_log_count

    def test_response_data_structure(self, authenticated_client, payment):
        """응답 데이터 구조 검증"""
        # Arrange
        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        data = response.data

        # 필수 필드 확인
        required_fields = [
            "message",
            "payment_id",
            "order_id",
            "order_number",
            "status",
            "fail_code",
            "fail_message",
        ]
        for field in required_fields:
            assert field in data, f"필수 필드 누락: {field}"

        # 데이터 타입 확인
        assert isinstance(data["payment_id"], int)
        assert isinstance(data["order_id"], int)
        assert isinstance(data["order_number"], str)
        assert data["status"] == "aborted"
        assert data["fail_code"] == "USER_CANCEL"

    def test_fail_reason_format(self, authenticated_client, payment):
        """실패 사유 저장 형식 확인"""
        # Arrange
        request_data = {
            "code": "TIMEOUT",
            "message": "결제 시간 초과",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()

        # fail_reason 형식: [CODE] message
        assert payment.fail_reason == "[TIMEOUT] 결제 시간 초과"


@pytest.mark.django_db
class TestPaymentFailBoundary:
    """경계값 테스트"""

    def test_long_fail_message(self, authenticated_client, payment):
        """긴 실패 메시지 처리"""
        # Arrange
        long_message = ("실패 사유 " * 80).strip()  # 480자, 마지막 공백 제거

        request_data = {
            "code": "USER_CANCEL",
            "message": long_message,
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"
        assert long_message in payment.fail_reason

    def test_special_characters_in_message(self, authenticated_client, payment):
        """특수문자 포함 메시지"""
        # Arrange
        special_message = "결제 실패: <script>alert('XSS')</script> & 특수문자 \"테스트\""

        request_data = {
            "code": "USER_CANCEL",
            "message": special_message,
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"
        assert special_message in payment.fail_reason

    def test_minimal_required_fields(self, authenticated_client, payment):
        """최소 필수 필드만 전송"""
        # Arrange
        request_data = {
            "code": "ERROR",
            "message": "실패",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert payment.status == "aborted"

    def test_unicode_characters_in_message(self, authenticated_client, payment):
        """유니코드 문자 포함 메시지"""
        # Arrange
        unicode_message = "결제 실패 😢 カード エラー 💳"

        request_data = {
            "code": "USER_CANCEL",
            "message": unicode_message,
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK

        payment.refresh_from_db()
        assert unicode_message in payment.fail_reason


@pytest.mark.django_db
class TestPaymentFailException:
    """예외 케이스"""

    def test_nonexistent_order_id(self, authenticated_client):
        """존재하지 않는 order_id"""
        # Arrange
        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": "NONEXISTENT_ORDER_ID_99999",
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "결제 정보를 찾을 수 없습니다" in str(response.data)

    def test_already_done_payment(self, authenticated_client, user, product):
        """이미 완료된 결제 (done 상태)"""
        # Arrange - 완료된 결제 생성
        from django.utils import timezone

        order = OrderFactory(
            user=user,
            status="paid",
            total_amount=product.price,
        )

        OrderItemFactory(
            order=order,
            product=product,
        )

        payment = PaymentFactory(
            order=order,
            status="done",  # 이미 완료된 상태
            approved_at=timezone.now(),
        )

        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "이미 완료된 결제입니다" in str(response.data)

    def test_already_canceled_payment(self, authenticated_client, user, product):
        """이미 취소된 결제"""
        # Arrange - 취소된 결제 생성
        from django.utils import timezone

        order = OrderFactory(
            user=user,
            status="canceled",
            total_amount=product.price,
        )

        OrderItemFactory(
            order=order,
            product=product,
        )

        payment = PaymentFactory(
            order=order,
            status="canceled",  # 이미 취소된 상태
            is_canceled=True,
            canceled_at=timezone.now(),
        )

        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "이미 취소된 결제입니다" in str(response.data)

    @pytest.mark.parametrize("payment_status", ["in_progress", "waiting_for_deposit", "expired"])
    def test_payment_past_the_window_is_not_failed(self, authenticated_client, payment, payment_status):
        """승인을 시작한 뒤의 결제는 고객이 실패로 바꿀 수 없다"""
        Payment.objects.filter(pk=payment.pk).update(status=payment_status)

        response = authenticated_client.post(
            "/api/payments/fail/",
            {"code": "USER_CANCEL", "message": "결제 취소", "order_id": payment.toss_order_id},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        payment.refresh_from_db()
        assert payment.status == payment_status
        assert not PaymentLog.objects.filter(payment=payment).exists()

    def test_missing_code_field(self, authenticated_client, payment):
        """필수 필드 누락 - code"""
        # Arrange
        request_data = {
            # "code": "USER_CANCEL",  # 누락
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "code" in str(response.data)

    def test_missing_message_field(self, authenticated_client, payment):
        """필수 필드 누락 - message"""
        # Arrange
        request_data = {
            "code": "USER_CANCEL",
            # "message": "결제 취소",  # 누락
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "message" in str(response.data)

    def test_missing_order_id_field(self, authenticated_client):
        """필수 필드 누락 - order_id"""
        # Arrange
        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            # "order_id": payment.toss_order_id,  # 누락
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "order_id" in str(response.data)

    def test_empty_request_body(self, authenticated_client):
        """빈 요청 본문"""
        # Arrange
        request_data = {}

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_invalid_json_format(self, authenticated_client):
        """잘못된 JSON 형식"""
        # Arrange - 문자열로 전송
        request_data = "invalid_json"

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            content_type="application/json",
        )

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_other_user_payment_fail_attempt(
        self,
        api_client,
        user,
        other_user,
        product,
    ):
        """타인의 결제 실패 처리 시도"""
        # Arrange - user의 주문/결제 생성
        order = OrderFactory(user=user)
        OrderItemFactory(order=order, product=product)
        payment = PaymentFactory(order=order)

        # other_user로 인증
        api_client.force_authenticate(user=other_user)

        request_data = {
            "code": "USER_CANCEL",
            "message": "권한 없는 실패 처리",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = api_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert - 보안: 본인 결제만 실패 처리 가능
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "결제 정보를 찾을 수 없습니다" in str(response.data)

        # Assert - Payment 상태 변경 없음
        payment.refresh_from_db()
        assert payment.status == "ready"

    def test_unexpected_exception_500_error(
        self,
        authenticated_client,
        payment,
        mocker,
    ):
        """Exception 500 에러 핸들링"""
        # Arrange - mark_as_failed에서 예외 발생
        mocker.patch.object(
            payment.__class__,
            "mark_as_failed",
            side_effect=RuntimeError("데이터베이스 오류"),
        )

        request_data = {
            "code": "USER_CANCEL",
            "message": "결제 취소",
            "order_id": payment.toss_order_id,
        }

        # Act
        response = authenticated_client.post(
            "/api/payments/fail/",
            request_data,
            format="json",
        )

        # Assert
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "결제 실패 처리 중 오류가 발생했습니다" in str(response.data)
        assert "message" in response.data


@pytest.mark.django_db(transaction=True)
class TestPaymentFailDuringApproval:
    """토스 승인 응답을 기다리는 사이에 실패 API 가 와도 돈과 재고, 포인트가 어긋나지 않는다"""

    def test_order_stays_paid_and_nothing_is_given_back(self, authenticated_client, payment, mocker):
        """예전에는 주문 취소가 열려 취소된 주문에 청구됐고, 고아 주문 정리가 재고를 돌려준 주문이 결제 완료가 됐다"""
        order = payment.order
        product = order.order_items.first().product
        # 주문하고 10분이 지나 결제하면 고아 주문 정리의 대기 시간은 이미 지나 있다
        Order.objects.filter(pk=order.pk).update(updated_at=timezone.now() - timedelta(minutes=11))
        product.refresh_from_db()
        stock_before = product.stock
        during = {}

        def customer_acts_while_toss_approves(payment_key, order_id, amount, **kwargs):
            during["fail"] = authenticated_client.post(
                "/api/payments/fail/",
                {"code": "USER_CANCEL", "message": "결제 취소", "order_id": payment.toss_order_id},
                format="json",
            ).status_code
            during["detected"] = detect_orphaned_orders()["detected"]
            during["cancel"] = authenticated_client.post(reverse("order-cancel", kwargs={"pk": order.pk})).status_code
            return TossResponseBuilder.success_response(payment_key=payment_key, order_id=order_id, amount=int(amount))

        mocker.patch(
            "shopping.utils.toss_payment.TossPaymentClient.confirm_payment",
            side_effect=customer_acts_while_toss_approves,
        )

        response = authenticated_client.post(
            reverse("payment-confirm"),
            {"payment_key": "key_fail_during_approval", "order_id": order.pk, "amount": int(payment.amount)},
            format="json",
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        assert during == {"fail": 400, "detected": 0, "cancel": 400}
        for row in (order, payment, product):
            row.refresh_from_db()
        assert (order.status, payment.status) == ("paid", "done")
        assert product.stock == stock_before


@pytest.mark.django_db(transaction=True)
class TestPayAgainAfterClosingWindow:
    """결제창을 닫은 고객이 같은 주문을 다시 결제한다"""

    @pytest.fixture
    def order(self, user, product):
        order = OrderFactory(user=user, status="confirmed", total_amount=product.price)
        OrderItemFactory(order=order, product=product, quantity=1)
        return order

    def _request(self, client, order, **extra):
        return client.post("/api/payments/request/", {"order_id": order.pk, **extra}, format="json")

    def _close_window(self, client, order):
        response = client.post(
            "/api/payments/fail/",
            {"code": "PAY_PROCESS_CANCELED", "message": "결제 취소", "order_id": order.order_number},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    @pytest.mark.parametrize("extra", [{}, {"idempotency_key": "same-key"}])
    def test_order_can_be_paid_again(self, authenticated_client, order, mocker, extra):
        """다시 요청하면 같은 결제가 결제 대기로 돌아오고 승인까지 끝난다"""
        first = self._request(authenticated_client, order, **extra).json()["payment_id"]
        self._close_window(authenticated_client, order)

        again = self._request(authenticated_client, order, **extra)

        assert again.status_code == status.HTTP_201_CREATED
        payment = Payment.objects.get(order=order)
        assert (again.json()["payment_id"], payment.pk, payment.status) == (first, first, "ready")
        assert PaymentLog.objects.filter(payment=payment, log_type="error").exists()  # 실패 기록은 남는다

        mocker.patch(
            "shopping.utils.toss_payment.TossPaymentClient.confirm_payment",
            return_value=TossResponseBuilder.success_response(
                payment_key="second_try", order_id=order.order_number, amount=int(payment.amount)
            ),
        )
        confirm = authenticated_client.post(
            reverse("payment-confirm"),
            {"payment_key": "second_try", "order_id": order.pk, "amount": int(payment.amount)},
            format="json",
        )

        assert confirm.status_code == status.HTTP_202_ACCEPTED
        order.refresh_from_db()
        payment.refresh_from_db()
        assert (order.status, payment.status) == ("paid", "done")

    def test_payment_that_reached_approval_is_not_reopened(self, authenticated_client, order):
        """토스 승인을 시작했던 결제는 재고를 돌려주는 작업이 예약돼 있어 다시 열지 않는다"""
        payment = PaymentService.create_payment(order, "card")
        Payment.objects.filter(pk=payment.pk).update(status="aborted", payment_key="rejected_by_toss")

        response = self._request(authenticated_client, order)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        payment.refresh_from_db()
        assert payment.status == "aborted"

    def test_cleanup_queued_before_the_retry_gives_nothing_back(self, authenticated_client, order, product, mocker):
        """고아 주문 정리가 예약된 뒤 고객이 다시 시도하면, 늦게 실행된 정리는 재고를 돌려주지 않는다"""
        self._request(authenticated_client, order)
        self._close_window(authenticated_client, order)
        Order.objects.filter(pk=order.pk).update(updated_at=timezone.now() - timedelta(minutes=11))
        product.refresh_from_db()
        stock_before = product.stock
        queued = mocker.patch("shopping.tasks.payment_tasks.rollback_payment_failure.delay")
        assert detect_orphaned_orders()["triggered"] == 1

        assert self._request(authenticated_client, order).status_code == status.HTTP_201_CREATED
        result = rollback_payment_failure(*queued.call_args.args, **queued.call_args.kwargs)

        assert result["status"] == "skipped"
        order.refresh_from_db()
        product.refresh_from_db()
        assert (order.status, product.stock) == ("confirmed", stock_before)

    def test_order_already_cleaned_up_is_not_reopened(self, authenticated_client, order):
        """정리가 먼저 끝나 재고를 돌려준 주문은 다시 결제할 수 없다"""
        self._request(authenticated_client, order)
        self._close_window(authenticated_client, order)
        rollback_payment_failure(order.pk, "Orphan detection", only_if_payment_failed=True)

        response = self._request(authenticated_client, order)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        order.refresh_from_db()
        assert (order.status, Payment.objects.get(order=order).status) == ("payment_failed", "aborted")
