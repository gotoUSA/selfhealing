"""
실제 응답을 OpenAPI 문서와 대조하는 계약 테스트

엔드포인트마다 성공 경로를 한 번 부르고, 받은 응답을 schemathesis의
``case.validate_response()``로 ``/api/schema/`` 문서와 대조한다.

- 대조하는 것: 상태 코드가 문서에 있는지, Content-Type, 응답 본문이 문서의 스키마와 맞는지
- 대조하지 않는 것: 오류 응답(4xx) 본문, 요청 본문 스키마
- 같은 엔드포인트를 다른 상태로 한 번 더 부를 때는 키 뒤에 ``(설명)``을 붙인다.
- 부르지 않는 엔드포인트는 ``NOT_CALLED``에 이유와 함께 적는다.
  문서에 새 엔드포인트가 생기면 ``test_every_documented_operation_is_classified``가 실패한다.
"""

from decimal import Decimal

import pytest
import requests
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken
from schemathesis import Response as SchemathesisResponse
from schemathesis.specs.openapi.checks import (
    content_type_conformance,
    response_schema_conformance,
    status_code_conformance,
)

from shopping.models.notification import Notification
from shopping.models.product import Category
from shopping.models.password_reset import PasswordResetToken
from shopping.tests.factories import (
    CartFactory,
    CartItemFactory,
    CategoryFactory,
    EmailVerificationTokenFactory,
    OrderFactory,
    OrderItemFactory,
    PaymentFactory,
    PointHistoryFactory,
    ProductAnswerFactory,
    ProductFactory,
    ProductQuestionFactory,
    ProductReviewFactory,
    ReturnFactory,
    ReturnItemFactory,
    UserFactory,
)

CHECKS = [status_code_conformance, content_type_conformance, response_schema_conformance]

PASSWORD = "ContractPass123!"
NEW_PASSWORD = "ContractNewPass456!"

# 문서에는 있지만 이 테스트가 부르지 않는 엔드포인트
NOT_CALLED = {
    "POST /api/auth/social/google/": "외부 OAuth 서버로 호출이 나감",
    "POST /api/auth/social/kakao/": "외부 OAuth 서버로 호출이 나감",
    "POST /api/auth/social/naver/": "외부 OAuth 서버로 호출이 나감",
    "POST /api/payments/confirm/": "토스 승인 API로 호출이 나감",
    "POST /api/payments/cancel/": "토스 취소 API로 호출이 나감",
    "POST /api/webhooks/toss/": "토스 서버가 부르는 콜백",
    "POST /api/test/memory/allocate/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "POST /api/test/memory/deallocate/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "GET /api/test/memory/debug-counters/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "POST /api/test/memory/gc-trigger/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "GET /api/test/memory/large-response/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "POST /api/test/memory/leak-simulate/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "POST /api/test/memory/release-all/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "POST /api/test/memory/reset-debug-counters/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "GET /api/test/memory/status/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
    "GET /api/test/memory/streaming-response/": "메모리 실험용, MEMORY_TEST_ENABLED로 꺼져 있음",
}

SCENARIOS = {}


def scenario(key):
    """``"METHOD /path/{param}/"`` 키로 시나리오를 등록한다. 시나리오는 (path 파라미터, 응답)을 돌려준다."""

    def register(func):
        SCENARIOS[key] = func
        return func

    return register


class Env:
    """시나리오가 같이 쓰는 기본 데이터: 구매자, 판매자, 판매자의 상품"""

    def __init__(self):
        self.buyer = UserFactory(username="contract_buyer", points=50000)
        self.buyer.set_password(PASSWORD)
        self.buyer.save()
        self.seller = UserFactory.seller(username="contract_seller")
        # 슬러그를 비워 두면 모델이 이름으로 한글 슬러그를 만든다 (운영 데이터와 같은 모양)
        self.category = Category.objects.create(name="의류")
        self.product = ProductFactory(seller=self.seller, category=self.category, price=Decimal("10000"), stock=100)

    def client(self, user=None):
        client = APIClient()
        if user is not None:
            token = RefreshToken.for_user(user)
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.access_token}")
        return client

    @property
    def anon(self):
        return self.client()

    @property
    def as_buyer(self):
        return self.client(self.buyer)

    @property
    def as_seller(self):
        return self.client(self.seller)

    def cart_item(self, quantity=1):
        cart = CartFactory(user=self.buyer, is_active=True)
        return CartItemFactory(cart=cart, product=self.product, quantity=quantity)

    def order(self, status="confirmed"):
        order = OrderFactory(user=self.buyer, status=status, total_amount=self.product.price)
        OrderItemFactory(order=order, product=self.product, quantity=1, price=self.product.price)
        return order

    def returned(self, status="requested"):
        order = self.order(status="delivered")
        return_request = ReturnFactory(order=order, user=self.buyer, status=status)
        ReturnItemFactory(return_request=return_request, order_item=order.order_items.first())
        return return_request

    def question(self, **kwargs):
        return ProductQuestionFactory(product=self.product, user=self.buyer, **kwargs)

    def answered_question(self):
        question = self.question(is_answered=True)
        ProductAnswerFactory(question=question, seller=self.seller)
        return question

    def notification(self):
        return Notification.objects.create(
            user=self.buyer, notification_type="order_status", title="주문 상태", message="배송이 시작되었습니다."
        )


# ==========================================
# 인증
# ==========================================


@scenario("POST /api/auth/register/")
def _(env):
    body = {"username": "newbie", "email": "newbie@test.com", "password": PASSWORD, "password2": PASSWORD}
    return {}, env.anon.post("/api/auth/register/", body, format="json")


@scenario("POST /api/auth/login/")
def _(env):
    return {}, env.anon.post("/api/auth/login/", {"username": env.buyer.username, "password": PASSWORD}, format="json")


@scenario("POST /api/auth/logout/")
def _(env):
    refresh = str(RefreshToken.for_user(env.buyer))
    return {}, env.as_buyer.post("/api/auth/logout/", {"refresh": refresh}, format="json")


@scenario("POST /api/auth/token/refresh/")
def _(env):
    refresh = str(RefreshToken.for_user(env.buyer))
    return {}, env.anon.post("/api/auth/token/refresh/", {"refresh": refresh}, format="json")


@scenario("GET /api/auth/token/verify/")
def _(env):
    return {}, env.as_buyer.get("/api/auth/token/verify/")


@scenario("GET /api/auth/email/status/")
def _(env):
    return {}, env.as_buyer.get("/api/auth/email/status/")


@scenario("GET /api/auth/email/verify/")
def _(env):
    token = EmailVerificationTokenFactory(user=UserFactory.unverified())
    return {}, env.anon.get("/api/auth/email/verify/", {"token": str(token.token)})


@scenario("POST /api/auth/email/verify/")
def _(env):
    token = EmailVerificationTokenFactory(user=UserFactory.unverified())
    client = env.client(token.user)
    return {}, client.post("/api/auth/email/verify/", {"code": token.verification_code}, format="json")


@scenario("POST /api/auth/email/send/")
def _(env):
    return {}, env.client(UserFactory.unverified()).post("/api/auth/email/send/", {}, format="json")


@scenario("POST /api/auth/email/resend/")
def _(env):
    token = EmailVerificationTokenFactory.recent(seconds_ago=120, user=UserFactory.unverified())
    return {}, env.client(token.user).post("/api/auth/email/resend/", {}, format="json")


@scenario("POST /api/auth/password/reset/request/")
def _(env):
    return {}, env.anon.post("/api/auth/password/reset/request/", {"email": env.buyer.email}, format="json")


@scenario("POST /api/auth/password/reset/confirm/")
def _(env):
    body = {
        "email": env.buyer.email,
        "token": PasswordResetToken.generate_token(user=env.buyer),
        "new_password": NEW_PASSWORD,
        "new_password2": NEW_PASSWORD,
    }
    return {}, env.anon.post("/api/auth/password/reset/confirm/", body, format="json")


# ==========================================
# 사용자
# ==========================================


@scenario("GET /api/users/profile/")
def _(env):
    return {}, env.as_buyer.get("/api/users/profile/")


@scenario("PUT /api/users/profile/")
def _(env):
    body = {"username": env.buyer.username, "email": env.buyer.email, "first_name": "길동"}
    return {}, env.as_buyer.put("/api/users/profile/", body, format="json")


@scenario("PATCH /api/users/profile/")
def _(env):
    return {}, env.as_buyer.patch("/api/users/profile/", {"first_name": "길동"}, format="json")


@scenario("POST /api/users/password/change/")
def _(env):
    body = {"old_password": PASSWORD, "new_password": NEW_PASSWORD, "new_password2": NEW_PASSWORD}
    return {}, env.as_buyer.post("/api/users/password/change/", body, format="json")


@scenario("POST /api/users/withdraw/")
def _(env):
    return {}, env.as_buyer.post("/api/users/withdraw/", {"password": PASSWORD}, format="json")


# ==========================================
# 상품, 카테고리, 리뷰
# ==========================================


@scenario("GET /api/products/")
def _(env):
    return {}, env.anon.get("/api/products/")


@scenario("GET /api/products/{id}/")
def _(env):
    return {"id": env.product.id}, env.anon.get(f"/api/products/{env.product.id}/")


@scenario("POST /api/products/")
def _(env):
    body = {
        "name": "새 상품",
        "category": env.category.id,
        "description": "설명",
        "price": "15000",
        "stock": 10,
        "sku": "CONTRACT-NEW-001",
    }
    return {}, env.as_seller.post("/api/products/", body, format="json")


@scenario("PUT /api/products/{id}/")
def _(env):
    body = {
        "name": "바뀐 상품",
        "category": env.category.id,
        "description": "바뀐 설명",
        "price": "12000",
        "stock": 5,
        "sku": env.product.sku,
    }
    return {"id": env.product.id}, env.as_seller.put(f"/api/products/{env.product.id}/", body, format="json")


@scenario("PATCH /api/products/{id}/")
def _(env):
    return {"id": env.product.id}, env.as_seller.patch(f"/api/products/{env.product.id}/", {"price": "11000"}, format="json")


@scenario("DELETE /api/products/{id}/")
def _(env):
    return {"id": env.product.id}, env.as_seller.delete(f"/api/products/{env.product.id}/")


@scenario("GET /api/products/{id}/reviews/")
def _(env):
    ProductReviewFactory(product=env.product, user=env.buyer)
    return {"id": env.product.id}, env.anon.get(f"/api/products/{env.product.id}/reviews/")


@scenario("POST /api/products/{id}/reviews/")
def _(env):
    body = {"rating": 5, "comment": "좋아요"}
    return {"id": env.product.id}, env.as_buyer.post(f"/api/products/{env.product.id}/reviews/", body, format="json")


@scenario("GET /api/products/best_rating/")
def _(env):
    ProductReviewFactory(product=env.product, user=env.buyer)
    return {}, env.anon.get("/api/products/best_rating/")


@scenario("GET /api/products/popular/")
def _(env):
    return {}, env.anon.get("/api/products/popular/")


@scenario("GET /api/products/search/")
def _(env):
    return {}, env.anon.get("/api/products/search/", {"q": env.product.name})


@scenario("GET /api/products/low_stock/")
def _(env):
    ProductFactory(seller=env.seller, category=env.category, stock=1)
    return {}, env.as_seller.get("/api/products/low_stock/")


@scenario("GET /api/categories/")
def _(env):
    return {}, env.anon.get("/api/categories/")


@scenario("GET /api/categories/{id}/")
def _(env):
    return {"id": env.category.id}, env.anon.get(f"/api/categories/{env.category.id}/")


@scenario("GET /api/categories/{id}/products/")
def _(env):
    return {"id": env.category.id}, env.anon.get(f"/api/categories/{env.category.id}/products/")


@scenario("GET /api/categories/tree/")
def _(env):
    CategoryFactory(parent=env.category)
    return {}, env.anon.get("/api/categories/tree/")


# ==========================================
# 상품 문의
# ==========================================


def _question_path(env, question, suffix=""):
    return {
        "product_pk": env.product.id,
        "id": question.id,
    }, f"/api/products/{env.product.id}/questions/{question.id}/{suffix}"


@scenario("GET /api/products/{product_pk}/questions/")
def _(env):
    env.question()
    env.answered_question()
    return {"product_pk": env.product.id}, env.anon.get(f"/api/products/{env.product.id}/questions/")


@scenario("POST /api/products/{product_pk}/questions/")
def _(env):
    body = {"title": "배송 문의", "content": "언제 오나요?"}
    return {"product_pk": env.product.id}, env.as_buyer.post(f"/api/products/{env.product.id}/questions/", body, format="json")


@scenario("GET /api/products/{product_pk}/questions/{id}/")
def _(env):
    params, path = _question_path(env, env.question())
    return params, env.as_buyer.get(path)


@scenario("PUT /api/products/{product_pk}/questions/{id}/")
def _(env):
    params, path = _question_path(env, env.question())
    return params, env.as_buyer.put(path, {"title": "바뀐 제목", "content": "바뀐 내용"}, format="json")


@scenario("PATCH /api/products/{product_pk}/questions/{id}/")
def _(env):
    params, path = _question_path(env, env.question())
    return params, env.as_buyer.patch(path, {"content": "바뀐 내용"}, format="json")


@scenario("DELETE /api/products/{product_pk}/questions/{id}/")
def _(env):
    params, path = _question_path(env, env.question())
    return params, env.as_buyer.delete(path)


@scenario("POST /api/products/{product_pk}/questions/{id}/answer/")
def _(env):
    params, path = _question_path(env, env.question(), "answer/")
    return params, env.as_seller.post(path, {"content": "내일 출고됩니다."}, format="json")


@scenario("PATCH /api/products/{product_pk}/questions/{id}/update_answer/")
def _(env):
    params, path = _question_path(env, env.answered_question(), "update_answer/")
    return params, env.as_seller.patch(path, {"content": "모레 출고됩니다."}, format="json")


@scenario("DELETE /api/products/{product_pk}/questions/{id}/delete_answer/")
def _(env):
    params, path = _question_path(env, env.answered_question(), "delete_answer/")
    return params, env.as_seller.delete(path)


@scenario("GET /api/my/questions/")
def _(env):
    env.question()
    env.answered_question()
    return {}, env.as_buyer.get("/api/my/questions/")


@scenario("GET /api/my/questions/{id}/")
def _(env):
    question = env.question()
    return {"id": question.id}, env.as_buyer.get(f"/api/my/questions/{question.id}/")


# ==========================================
# 장바구니
# ==========================================


@scenario("GET /api/cart/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.get("/api/cart/")


@scenario("GET /api/cart/ (비로그인)")
def _(env):
    return {}, env.anon.get("/api/cart/")


@scenario("GET /api/cart/items/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.get("/api/cart/items/")


@scenario("GET /api/cart/summary/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.get("/api/cart/summary/")


@scenario("GET /api/cart/check_stock/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.get("/api/cart/check_stock/")


@scenario("POST /api/cart/add_item/")
def _(env):
    return {}, env.as_buyer.post("/api/cart/add_item/", {"product_id": env.product.id, "quantity": 1}, format="json")


@scenario("POST /api/cart/bulk_add/")
def _(env):
    body = {"items": [{"product_id": env.product.id, "quantity": 2}]}
    return {}, env.as_buyer.post("/api/cart/bulk_add/", body, format="json")


@scenario("POST /api/cart/cleanup/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.post("/api/cart/cleanup/", {}, format="json")


@scenario("POST /api/cart/clear/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.post("/api/cart/clear/", {"confirm": True}, format="json")


@scenario("POST /api/cart/update_prices/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.post("/api/cart/update_prices/", {}, format="json")


@scenario("PATCH /api/cart/items/{id}/")
def _(env):
    item = env.cart_item()
    return {"id": item.id}, env.as_buyer.patch(f"/api/cart/items/{item.id}/", {"quantity": 3}, format="json")


@scenario("PATCH /api/cart/items/{id}/ (수량 0이면 삭제)")
def _(env):
    item = env.cart_item()
    return {"id": item.id}, env.as_buyer.patch(f"/api/cart/items/{item.id}/", {"quantity": 0}, format="json")


@scenario("DELETE /api/cart/items/{id}/")
def _(env):
    item = env.cart_item()
    return {"id": item.id}, env.as_buyer.delete(f"/api/cart/items/{item.id}/")


@scenario("GET /api/cart-items/")
def _(env):
    env.cart_item()
    return {}, env.as_buyer.get("/api/cart-items/")


@scenario("POST /api/cart-items/")
def _(env):
    return {}, env.as_buyer.post("/api/cart-items/", {"product_id": env.product.id, "quantity": 1}, format="json")


@scenario("PUT /api/cart-items/{id}/")
def _(env):
    item = env.cart_item()
    return {"id": item.id}, env.as_buyer.put(f"/api/cart-items/{item.id}/", {"quantity": 2}, format="json")


@scenario("DELETE /api/cart-items/{id}/")
def _(env):
    item = env.cart_item()
    return {"id": item.id}, env.as_buyer.delete(f"/api/cart-items/{item.id}/")


# ==========================================
# 찜
# ==========================================


@scenario("GET /api/wishlist/")
def _(env):
    env.buyer.wishlist_products.add(env.product)
    return {}, env.as_buyer.get("/api/wishlist/")


@scenario("POST /api/wishlist/add/")
def _(env):
    return {}, env.as_buyer.post("/api/wishlist/add/", {"product_id": env.product.id}, format="json")


@scenario("POST /api/wishlist/bulk_add/")
def _(env):
    return {}, env.as_buyer.post("/api/wishlist/bulk_add/", {"product_ids": [env.product.id]}, format="json")


@scenario("GET /api/wishlist/check/")
def _(env):
    return {}, env.as_buyer.get("/api/wishlist/check/", {"product_id": env.product.id})


@scenario("DELETE /api/wishlist/clear/")
def _(env):
    env.buyer.wishlist_products.add(env.product)
    return {}, env.as_buyer.delete("/api/wishlist/clear/?confirm=true")


@scenario("POST /api/wishlist/move_to_cart/")
def _(env):
    env.buyer.wishlist_products.add(env.product)
    return {}, env.as_buyer.post("/api/wishlist/move_to_cart/", {"product_ids": [env.product.id]}, format="json")


@scenario("DELETE /api/wishlist/remove/")
def _(env):
    env.buyer.wishlist_products.add(env.product)
    return {}, env.as_buyer.delete(f"/api/wishlist/remove/?product_id={env.product.id}")


@scenario("GET /api/wishlist/stats/")
def _(env):
    env.buyer.wishlist_products.add(env.product)
    return {}, env.as_buyer.get("/api/wishlist/stats/")


@scenario("POST /api/wishlist/toggle/")
def _(env):
    return {}, env.as_buyer.post("/api/wishlist/toggle/", {"product_id": env.product.id}, format="json")


# ==========================================
# 알림
# ==========================================


@scenario("GET /api/notifications/")
def _(env):
    env.notification()
    return {}, env.as_buyer.get("/api/notifications/")


@scenario("GET /api/notifications/{id}/")
def _(env):
    notification = env.notification()
    return {"id": notification.id}, env.as_buyer.get(f"/api/notifications/{notification.id}/")


@scenario("GET /api/notifications/unread/")
def _(env):
    env.notification()
    return {}, env.as_buyer.get("/api/notifications/unread/")


@scenario("POST /api/notifications/mark_read/")
def _(env):
    notification = env.notification()
    return {}, env.as_buyer.post("/api/notifications/mark_read/", {"notification_ids": [notification.id]}, format="json")


@scenario("DELETE /api/notifications/clear/")
def _(env):
    notification = env.notification()
    notification.is_read = True
    notification.save()
    return {}, env.as_buyer.delete("/api/notifications/clear/")


# ==========================================
# 주문
# ==========================================


@scenario("GET /api/orders/")
def _(env):
    env.order()
    return {}, env.as_buyer.get("/api/orders/")


@scenario("POST /api/orders/")
def _(env):
    env.cart_item()
    body = {
        "shipping_name": "홍길동",
        "shipping_phone": "010-1234-5678",
        "shipping_postal_code": "12345",
        "shipping_address": "서울시 강남구 테스트로 123",
        "shipping_address_detail": "101호",
    }
    return {}, env.as_buyer.post("/api/orders/", body, format="json")


@scenario("GET /api/orders/{id}/")
def _(env):
    order = env.order()
    return {"id": order.id}, env.as_buyer.get(f"/api/orders/{order.id}/")


@scenario("POST /api/orders/{id}/cancel/")
def _(env):
    order = env.order(status="pending")
    return {"id": order.id}, env.as_buyer.post(f"/api/orders/{order.id}/cancel/", {}, format="json")


# ==========================================
# 결제
# ==========================================


@scenario("GET /api/payments/")
def _(env):
    PaymentFactory.done(order=env.order(status="paid"))
    return {}, env.as_buyer.get("/api/payments/")


@scenario("GET /api/payments/{payment_id}/")
def _(env):
    payment = PaymentFactory.done(order=env.order(status="paid"))
    return {"payment_id": payment.id}, env.as_buyer.get(f"/api/payments/{payment.id}/")


@scenario("GET /api/payments/{payment_id}/status/")
def _(env):
    payment = PaymentFactory(order=env.order())
    return {"payment_id": payment.id}, env.as_buyer.get(f"/api/payments/{payment.id}/status/")


@scenario("GET /api/payments/verify-stock/")
def _(env):
    order = env.order()
    return {}, env.as_buyer.get("/api/payments/verify-stock/", {"order_id": order.id})


@scenario("POST /api/payments/request/")
def _(env):
    order = env.order()
    return {}, env.as_buyer.post("/api/payments/request/", {"order_id": order.id}, format="json")


@scenario("POST /api/payments/fail/")
def _(env):
    payment = PaymentFactory(order=env.order())
    body = {"order_id": payment.toss_order_id, "code": "USER_CANCEL", "message": "사용자가 결제를 취소했습니다."}
    return {}, env.as_buyer.post("/api/payments/fail/", body, format="json")


@scenario("POST /api/payments/points-only/")
def _(env):
    order = OrderFactory.with_full_points(user=env.buyer)
    OrderItemFactory(order=order, product=env.product, quantity=1, price=env.product.price)
    return {}, env.as_buyer.post("/api/payments/points-only/", {"order_id": order.id}, format="json")


# ==========================================
# 포인트
# ==========================================


@scenario("POST /api/points/check/")
def _(env):
    return {}, env.as_buyer.post("/api/points/check/", {"order_amount": 20000, "use_points": 1000}, format="json")


@scenario("GET /api/points/my/")
def _(env):
    PointHistoryFactory.earn(user=env.buyer)
    return {}, env.as_buyer.get("/api/points/my/")


@scenario("GET /api/points/history/")
def _(env):
    PointHistoryFactory.earn(user=env.buyer)
    return {}, env.as_buyer.get("/api/points/history/")


@scenario("GET /api/points/expiring/")
def _(env):
    PointHistoryFactory.earn_expiring_soon(user=env.buyer)
    return {}, env.as_buyer.get("/api/points/expiring/")


@scenario("GET /api/points/statistics/")
def _(env):
    PointHistoryFactory.earn(user=env.buyer)
    PointHistoryFactory.use(user=env.buyer)
    return {}, env.as_buyer.get("/api/points/statistics/")


# ==========================================
# 반품, 교환
# ==========================================


@scenario("GET /api/returns/")
def _(env):
    env.returned()
    return {}, env.as_buyer.get("/api/returns/")


@scenario("POST /api/returns/")
def _(env):
    order = env.order(status="delivered")
    body = {
        "order_id": order.id,
        "type": "refund",
        "reason": "change_of_mind",
        "reason_detail": "단순 변심",
        "items": [{"order_item_id": order.order_items.first().id, "quantity": 1}],
        "refund_account_bank": "신한은행",
        "refund_account_number": "110-123-456789",
        "refund_account_holder": "홍길동",
    }
    return {}, env.as_buyer.post("/api/returns/", body, format="json")


@scenario("GET /api/returns/{id}/")
def _(env):
    return_request = env.returned()
    return {"id": return_request.id}, env.as_buyer.get(f"/api/returns/{return_request.id}/")


@scenario("PATCH /api/returns/{id}/")
def _(env):
    return_request = env.returned(status="approved")
    body = {"return_shipping_company": "CJ대한통운", "return_tracking_number": "123456789012"}
    return {"id": return_request.id}, env.as_buyer.patch(f"/api/returns/{return_request.id}/", body, format="json")


@scenario("DELETE /api/returns/{id}/")
def _(env):
    return_request = env.returned()
    return {"id": return_request.id}, env.as_buyer.delete(f"/api/returns/{return_request.id}/")


@scenario("GET /api/seller/returns/")
def _(env):
    env.returned()
    return {}, env.as_seller.get("/api/seller/returns/")


@scenario("GET /api/seller/returns/{id}/")
def _(env):
    return_request = env.returned()
    return {"id": return_request.id}, env.as_seller.get(f"/api/seller/returns/{return_request.id}/")


@scenario("POST /api/seller/returns/{id}/approve/")
def _(env):
    return_request = env.returned()
    return {"id": return_request.id}, env.as_seller.post(
        f"/api/seller/returns/{return_request.id}/approve/", {}, format="json"
    )


@scenario("POST /api/seller/returns/{id}/reject/")
def _(env):
    return_request = env.returned()
    body = {"rejected_reason": "상품 하자가 아님"}
    return {"id": return_request.id}, env.as_seller.post(
        f"/api/seller/returns/{return_request.id}/reject/", body, format="json"
    )


@scenario("POST /api/seller/returns/{id}/confirm-receive/")
def _(env):
    return_request = env.returned(status="shipping")
    return {"id": return_request.id}, env.as_seller.post(
        f"/api/seller/returns/{return_request.id}/confirm-receive/", {}, format="json"
    )


@scenario("POST /api/seller/returns/{id}/complete/")
def _(env):
    return_request = env.returned(status="received")
    PaymentFactory.done(order=return_request.order)
    return {"id": return_request.id}, env.as_seller.post(
        f"/api/seller/returns/{return_request.id}/complete/", {}, format="json"
    )


# ==========================================
# 대조
# ==========================================


def to_schemathesis_response(response):
    """Django 테스트 클라이언트 응답을 schemathesis Response로 옮긴다."""
    request = requests.Request(
        method=response.wsgi_request.method,
        url=response.wsgi_request.build_absolute_uri(),
    ).prepare()
    return SchemathesisResponse(
        status_code=response.status_code,
        headers={name.lower(): [value] for name, value in response.items()},
        content=response.content,
        request=request,
        elapsed=0.0,
        verify=False,
        message=response.reason_phrase,
    )


def operation_key(key):
    """ "GET /api/cart/ (비로그인)" -> "GET /api/cart/" """
    return key.split(" (", 1)[0]


def documented_operations(openapi_schema):
    keys = set()
    for result in openapi_schema.get_all_operations():
        operation = result.ok() if hasattr(result, "ok") else result
        keys.add(f"{operation.method.upper()} {operation.path}")
    return keys


@pytest.mark.schema
@pytest.mark.django_db
@pytest.mark.parametrize("key", sorted(SCENARIOS))
def test_success_response_matches_openapi_document(key, openapi_schema):
    # Arrange
    env = Env()
    method, path = operation_key(key).split(" ", 1)
    operation = openapi_schema[path][method]

    # Act
    path_parameters, response = SCENARIOS[key](env)

    # Assert
    assert 200 <= response.status_code < 300, f"{key}: 성공 경로가 아님 ({response.status_code}) {response.content[:300]!r}"
    if response.status_code == 204:
        # 테스트 클라이언트는 204 본문을 지우므로 뷰가 넘긴 데이터로 확인한다 (실제 서버는 본문을 그대로 보냄)
        assert getattr(response, "data", None) is None, f"{key}: 204에 본문을 담음 {response.data!r}"
    case = operation.Case(path_parameters=path_parameters)
    case.validate_response(to_schemathesis_response(response), checks=CHECKS)


@pytest.mark.schema
@pytest.mark.django_db
def test_every_documented_operation_is_classified(openapi_schema):
    documented = documented_operations(openapi_schema)
    called = {operation_key(key) for key in SCENARIOS}

    unclassified = documented - called - set(NOT_CALLED)
    stale = (called | set(NOT_CALLED)) - documented
    overlap = called & set(NOT_CALLED)

    assert not unclassified, f"시나리오도 NOT_CALLED도 아닌 엔드포인트: {sorted(unclassified)}"
    assert not stale, f"문서에 없는 엔드포인트: {sorted(stale)}"
    assert not overlap, f"시나리오와 NOT_CALLED에 둘 다 있음: {sorted(overlap)}"
