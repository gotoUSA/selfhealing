"""
주문 총액과 주문 항목 합계가 같은지 테스트

총액(결제 금액)은 주문 요청 때 계산하고, 항목 가격과 수량은 워커가 나중에 장바구니에서 읽는다.
그 사이 가격이나 장바구니가 바뀌면 낸 돈과 항목이 어긋난다. 반품 환불은 항목 가격으로 계산하므로
낸 것보다 많이 돌려줄 수도 있다. 워커는 합계가 다르면 재고를 건드리지 않고 주문을 실패로 닫는다.
"""

from decimal import Decimal

import pytest

from shopping.constants import ORDER_AMOUNT_CHANGED_FAILURE_REASON
from shopping.models.cart import Cart, CartItem
from shopping.models.product import Product
from shopping.services.cart_service import CartService
from shopping.services.order_service import OrderService
from shopping.tasks.order_tasks import process_order_heavy_tasks

SHIPPING = {
    "shipping_name": "홍길동",
    "shipping_phone": "010-1234-5678",
    "shipping_postal_code": "12345",
    "shipping_address": "서울시 강남구",
    "shipping_address_detail": "101호",
}


@pytest.fixture
def requested_order(user, product, mocker):
    """주문 요청은 끝났고 워커는 아직 처리하지 않은 주문 (상품 1개, 수량 1)"""
    cart = Cart.objects.create(user=user, is_active=True)
    CartItem.objects.create(cart=cart, product=product, quantity=1)
    mocker.patch.object(process_order_heavy_tasks, "delay")
    order, _ = OrderService.create_order_hybrid(user=user, cart=cart, **SHIPPING)
    return order


def _assert_closed_without_side_effects(order, product, initial_stock):
    order.refresh_from_db()
    assert order.status == "failed"
    assert order.failure_reason == ORDER_AMOUNT_CHANGED_FAILURE_REASON
    assert order.order_items.count() == 0
    product.refresh_from_db()
    assert product.stock == initial_stock
    order.cart.refresh_from_db()
    assert order.cart.is_active is True  # 다시 주문할 수 있다


@pytest.mark.django_db(transaction=True)
class TestOrderAmountMatchesItems:
    @pytest.mark.parametrize("difference", [Decimal("2000"), Decimal("-2000")])
    def test_price_changed_before_processing_closes_the_order(self, requested_order, product, difference):
        """요청 뒤 처리 전에 가격이 바뀌면 옛 총액으로 새 가격의 항목을 만들지 않는다"""
        initial_stock = product.stock
        Product.objects.filter(pk=product.pk).update(price=product.price + difference)

        result = process_order_heavy_tasks(order_id=requested_order.id, cart_id=requested_order.cart_id)

        assert result["status"] == "failed"
        assert result["reason"] == "amount_changed"
        _assert_closed_without_side_effects(requested_order, product, initial_stock)

    def test_quantity_changed_before_processing_closes_the_order(self, requested_order, product):
        """주문 직전에 장바구니를 읽은 수량 변경 요청이 주문 뒤에 저장돼도 1개 값으로 5개를 팔지 않는다"""
        initial_stock = product.stock
        cart = Cart.objects.get(pk=requested_order.cart_id)
        CartService.update_item_quantity(cart, cart.items.get().id, 5)

        result = process_order_heavy_tasks(order_id=requested_order.id, cart_id=cart.id)

        assert result["reason"] == "amount_changed"
        _assert_closed_without_side_effects(requested_order, product, initial_stock)

    def test_points_are_not_used_when_the_order_is_closed(self, user, requested_order, product):
        """합계가 달라 닫은 주문은 포인트를 쓰지 않는다"""
        user.points = 5000
        user.save(update_fields=["points"])
        Product.objects.filter(pk=product.pk).update(price=product.price + 1000)

        process_order_heavy_tasks(order_id=requested_order.id, cart_id=requested_order.cart_id, use_points=1000)

        user.refresh_from_db()
        assert user.points == 5000

    def test_unchanged_order_is_confirmed_with_matching_total(self, requested_order):
        """바뀐 것이 없으면 확정되고, 항목 합계가 주문 총액과 같다"""
        result = process_order_heavy_tasks(order_id=requested_order.id, cart_id=requested_order.cart_id)

        assert result["status"] == "success"
        requested_order.refresh_from_db()
        assert requested_order.status == "confirmed"
        assert sum(item.get_subtotal() for item in requested_order.order_items.all()) == requested_order.total_amount
