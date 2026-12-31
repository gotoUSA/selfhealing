"""
결제가 끝나도 주문 뒤에 새로 담은 장바구니는 그대로인지 테스트

주문에 쓴 장바구니는 주문 요청 때 이미 비활성화된다. 결제 마감이 사용자의 활성 장바구니를 끄면
주문한 뒤 새로 담은 상품이 사라진다. 웹훅 입구는 webhook/ 테스트에 있다.
"""

import pytest
from rest_framework import status

from shopping.models.cart import Cart, CartItem
from shopping.services.payment_service import PaymentService
from shopping.tests.factories import TossResponseBuilder


@pytest.fixture
def new_cart(user, product):
    """주문한 뒤 새로 담은 장바구니"""
    cart = Cart.objects.create(user=user, is_active=True)
    CartItem.objects.create(cart=cart, product=product, quantity=1)
    return cart


@pytest.fixture
def toss_approves(mocker, order, payment):
    mocker.patch(
        "shopping.utils.toss_payment.TossPaymentClient.confirm_payment",
        return_value=TossResponseBuilder.success_response(
            payment_key="test_key", order_id=order.id, amount=int(payment.amount)
        ),
    )


def _assert_paid_and_cart_kept(order, cart):
    order.refresh_from_db()
    assert order.status == "paid"
    cart.refresh_from_db()
    assert cart.is_active is True
    assert cart.items.count() == 1


@pytest.mark.django_db
class TestPaymentKeepsNewCart:
    def test_confirm_api(self, authenticated_client, order, payment, new_cart, toss_approves):
        """결제 승인 API (Celery finalize_payment_confirm)"""
        response = authenticated_client.post(
            "/api/payments/confirm/",
            {"order_id": order.id, "payment_key": "test_key", "amount": int(payment.amount)},
            format="json",
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        _assert_paid_and_cart_kept(order, new_cart)

    def test_success_page(self, user, order, payment, new_cart, toss_approves):
        """결제 완료 화면 (confirm_payment_sync)"""
        PaymentService.confirm_payment_sync(payment, "test_key", order.id, int(payment.amount), user)

        _assert_paid_and_cart_kept(order, new_cart)

    def test_points_only(self, authenticated_client, order, new_cart):
        """포인트 전액 결제"""
        order.used_points = int(order.total_amount)
        order.final_amount = 0
        order.save(update_fields=["used_points", "final_amount"])

        response = authenticated_client.post("/api/payments/points-only/", {"order_id": order.id}, format="json")

        assert response.status_code == status.HTTP_200_OK
        _assert_paid_and_cart_kept(order, new_cart)
