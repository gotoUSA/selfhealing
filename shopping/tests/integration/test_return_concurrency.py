"""
환불/교환 동시성 테스트

Purpose:
    동일 Return에 대한 동시 환불/교환 처리 요청 시 데이터 정합성 검증

Test Categories:
    A. Core Invariant Tests (핵심 불변 조건):
        - 동일 Return 중복 처리 방지
        - 포인트 정합성 (1회만 회수)
        - 재고 정합성 (1회만 복원)
    B. State Transition Tests (상태 전이):
        - approve/reject 동시 요청
        - 수령 확인 동시 요청
    C. Scale Tests:
        - 동일 사용자 다중 환불 동시 처리
    D. Lock Order Tests (락 순서):
        - 교환과 환불도 주문과 같은 상품 ID 순으로 상품을 잠그는지

Concurrency Control:
    - select_for_update - Return 행 단위 락
    - 상태 체크 + 트랜잭션

주의: 이 테스트는 기본적인 동시성 동작만 검증합니다.
실제 대규모 동시성 테스트는 Locust를 사용하세요.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import DatabaseError, connection, transaction
from django.utils import timezone

import pytest

from shopping.models.point import PointHistory
from shopping.models.product import Product
from shopping.models.return_request import Return
from shopping.services.order_service import OrderService
from shopping.services.return_service import ReturnService
from shopping.tests.factories import (
    CartFactory,
    OrderFactory,
    OrderItemFactory,
    PaymentFactory,
    PointHistoryFactory,
    ProductFactory,
    ReturnFactory,
    ReturnItemFactory,
    TossResponseBuilder,
    UserFactory,
)

# 토스 부분 취소 API — 실제 응답 모양(complete_refund 가 cancels[]·canceledAt 를 결제 행에 저장한다).
# 스레드마다 patch 를 걸고 풀면 한 스레드가 푼 순간 다른 스레드가 진짜 클라이언트를 부를 수 있어, 스레드 풀 바깥에서 한 번 건다
TOSS_CANCEL = "shopping.utils.toss_payment.TossPaymentClient.cancel_payment"


def _toss_cancel(payment_key, cancel_reason, **kwargs):
    return TossResponseBuilder.cancel_response(payment_key=payment_key, cancel_reason=cancel_reason)


# =============================================================================
# 헬퍼 함수
# =============================================================================


def close_db_connection():
    """스레드별 DB 연결 정리 - 멀티스레딩 테스트 필수"""
    connection.close()


# =============================================================================
# A. 핵심 불변 조건 테스트 (Core Invariant Tests)
# =============================================================================


@pytest.mark.django_db(transaction=True)
@pytest.mark.concurrency
@pytest.mark.return_race
class TestRefundDuplicatePreventionInvariant:
    """
    핵심 불변 조건: 동일 Return 중복 환불 방지

    Purpose:
        동일 Return에 대한 동시 환불 요청 시 1번만 처리
    Type:
        Core invariant test (must never fail)
    Concurrency Control:
        select_for_update + 상태 체크
    """

    def test_concurrent_complete_refund_same_return_only_one_succeeds(self):
        """
        Purpose:
            동일 Return에 대해 2회 동시 환불 요청 시 1회만 성공
        Scenario:
            Return 1건 received 상태, 2개 스레드 동시 complete_refund 호출
        Expected:
            1개 성공, 1개 상태 오류로 실패, 중복 처리 없음
        """
        # Arrange
        product = ProductFactory(stock=10)
        user = UserFactory(points=5000)
        order = OrderFactory.delivered(user=user, earned_points=100)
        order_item = OrderItemFactory(order=order, product=product, quantity=1)

        PointHistoryFactory.earn(
            user=user,
            points=100,
            balance=5000,
            order=order,
            expires_at=timezone.now() + timedelta(days=365),
        )

        return_obj = ReturnFactory.received(type="refund", order=order, user=user)
        ReturnItemFactory(return_request=return_obj, order_item=order_item, quantity=1)
        return_obj.refund_amount = Decimal("10000")
        return_obj.save()

        PaymentFactory(order=order, status="done", payment_key="test_key_123")

        initial_points = user.points
        return_id = return_obj.id

        def call_complete_refund(ret_id: int) -> dict:
            close_db_connection()
            try:
                ret = Return.objects.get(id=ret_id)
                result = ReturnService.complete_refund(ret)
                return {"success": True, "status": result.status}
            except ValueError as e:
                return {"success": False, "error": str(e)}
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)}"}

        # Act
        with patch(TOSS_CANCEL, side_effect=_toss_cancel), ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(call_complete_refund, return_id) for _ in range(2)]
            results = [f.result() for f in as_completed(futures)]

        # Assert
        success_count = sum(1 for r in results if r["success"])
        failure_count = sum(1 for r in results if not r["success"])

        assert success_count == 1, f"정확히 1개만 성공. 실제: {success_count}"
        assert failure_count == 1, f"정확히 1개 실패. 실제: {failure_count}"

        # 실패 이유 확인
        failed_results = [r for r in results if not r["success"]]
        assert any("반품 도착 상태에서만" in r["error"] for r in failed_results), f"상태 오류여야 함: {failed_results}"

        # 상태 확인
        return_obj.refresh_from_db()
        assert return_obj.status == "completed"

        # 포인트 정합성 (1번만 차감)
        user.refresh_from_db()
        assert user.points == initial_points - 100

        # cancel_deduct 이력 1개만
        cancel_count = PointHistory.objects.filter(user=user, type="cancel_deduct", order=order).count()
        assert cancel_count == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.concurrency
@pytest.mark.return_race
class TestRefundPointInvariant:
    """
    핵심 불변 조건: 환불 시 포인트 정합성

    Purpose:
        동시 환불 처리 시 포인트가 정확히 1회만 회수됨
    Type:
        Core invariant test (must never fail)
    """

    def test_concurrent_5_refunds_same_user_point_integrity(self):
        """
        Purpose:
            동일 사용자 5개 Return 동시 환불 시 포인트 정합성 유지
        Scenario:
            사용자 10000P, 5개 주문 각 100P 적립, 5개 환불 동시 처리
        Expected:
            최종 포인트 = 10000 - 500 = 9500P
        """
        # Arrange
        user = UserFactory(points=10000)
        returns = []

        for i in range(5):
            product = ProductFactory(stock=10)
            order = OrderFactory.delivered(user=user, earned_points=100)
            order_item = OrderItemFactory(order=order, product=product, quantity=1)

            PointHistoryFactory.earn(
                user=user,
                points=100,
                balance=10000,
                order=order,
                expires_at=timezone.now() + timedelta(days=365),
            )

            return_obj = ReturnFactory.received(type="refund", order=order, user=user)
            ReturnItemFactory(return_request=return_obj, order_item=order_item, quantity=1)
            return_obj.refund_amount = Decimal("10000")
            return_obj.save()

            PaymentFactory(order=order, status="done", payment_key=f"test_key_{i}")
            returns.append(return_obj)

        initial_points = user.points

        def call_complete_refund(ret_id: int) -> dict:
            close_db_connection()
            try:
                ret = Return.objects.get(id=ret_id)
                ReturnService.complete_refund(ret)
                return {"success": True, "return_id": ret_id}
            except Exception as e:
                return {"success": False, "error": str(e)}

        # Act
        with patch(TOSS_CANCEL, side_effect=_toss_cancel), ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(call_complete_refund, r.id) for r in returns]
            results = [f.result() for f in as_completed(futures)]

        # Assert
        success_count = sum(1 for r in results if r["success"])
        assert success_count == 5, f"모두 성공. 실제: {success_count}"

        # 포인트 정합성
        user.refresh_from_db()
        expected_points = initial_points - (100 * 5)
        assert user.points == expected_points, f"포인트 정합성. 예상: {expected_points}, 실제: {user.points}"

        # cancel_deduct 이력 5개
        cancel_count = PointHistory.objects.filter(user=user, type="cancel_deduct").count()
        assert cancel_count == 5


@pytest.mark.django_db(transaction=True)
@pytest.mark.concurrency
@pytest.mark.return_race
class TestExchangeStockInvariant:
    """
    핵심 불변 조건: 교환 시 재고 정합성

    Purpose:
        동시 교환 처리 시 재고가 정확히 1회만 조정됨
    Type:
        Core invariant test (must never fail)
    """

    def test_concurrent_complete_exchange_same_return_stock_integrity(self):
        """
        Purpose:
            동일 Return에 대해 2회 동시 교환 요청 시 재고 1회만 조정
        Scenario:
            Return 1건 received 상태, 2개 스레드 동시 complete_exchange 호출
        Expected:
            1개 성공, 교환 상품 재고 1 감소, 반품 상품 재고 1 증가
        """
        # Arrange
        original_product = ProductFactory(stock=10)
        exchange_product = ProductFactory(stock=5)

        order = OrderFactory.delivered()
        order_item = OrderItemFactory(order=order, product=original_product, quantity=1)

        return_obj = ReturnFactory.received(type="exchange", order=order, exchange_product=exchange_product)
        ReturnItemFactory(return_request=return_obj, order_item=order_item, quantity=1)

        return_id = return_obj.id
        initial_exchange_stock = exchange_product.stock
        initial_original_stock = original_product.stock

        def call_complete_exchange(ret_id: int) -> dict:
            close_db_connection()
            try:
                ret = Return.objects.get(id=ret_id)
                result = ReturnService.complete_exchange(
                    ret,
                    exchange_tracking_number="123456789012",
                    exchange_shipping_company="CJ대한통운",
                )
                return {"success": True, "status": result.status}
            except ValueError as e:
                return {"success": False, "error": str(e)}
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)}"}

        # Act
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(call_complete_exchange, return_id) for _ in range(2)]
            results = [f.result() for f in as_completed(futures)]

        # Assert
        success_count = sum(1 for r in results if r["success"])
        failure_count = sum(1 for r in results if not r["success"])

        assert success_count == 1, f"1개만 성공. 실제: {success_count}"
        assert failure_count == 1, f"1개 실패. 실제: {failure_count}"

        # 재고 정합성
        exchange_product.refresh_from_db()
        original_product.refresh_from_db()

        assert exchange_product.stock == initial_exchange_stock - 1, "교환 재고 1 감소"
        assert original_product.stock == initial_original_stock + 1, "반품 재고 1 증가"

    def test_exchange_last_stock_only_one_succeeds(self):
        """
        Purpose:
            교환 상품 재고 1개일 때 2개 교환 동시 요청 시 1개만 성공
        Scenario:
            교환 상품 재고 = 1, 2건 교환 동시 요청
        Expected:
            1건 성공, 1건 재고 부족 실패, 재고 = 0 (음수 안됨)
        """
        # Arrange
        exchange_product = ProductFactory(stock=1)

        returns = []
        for _ in range(2):
            original_product = ProductFactory(stock=10)
            order = OrderFactory.delivered()
            order_item = OrderItemFactory(order=order, product=original_product, quantity=1)

            return_obj = ReturnFactory.received(type="exchange", order=order, exchange_product=exchange_product)
            ReturnItemFactory(return_request=return_obj, order_item=order_item, quantity=1)
            returns.append(return_obj)

        def call_complete_exchange(ret_id: int) -> dict:
            close_db_connection()
            try:
                ret = Return.objects.get(id=ret_id)
                ReturnService.complete_exchange(
                    ret,
                    exchange_tracking_number="123456789012",
                    exchange_shipping_company="CJ대한통운",
                )
                return {"success": True}
            except ValueError as e:
                return {"success": False, "error": str(e)}
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)}"}

        # Act
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(call_complete_exchange, r.id) for r in returns]
            results = [f.result() for f in as_completed(futures)]

        # Assert
        success_count = sum(1 for r in results if r["success"])
        failure_count = sum(1 for r in results if not r["success"])

        assert success_count == 1, f"1개만 성공. 실제: {success_count}"
        assert failure_count == 1, f"1개 재고 부족. 실제: {failure_count}"

        # 재고 = 0 (음수 안됨)
        exchange_product.refresh_from_db()
        assert exchange_product.stock == 0, f"재고 = 0. 실제: {exchange_product.stock}"

        # 실패 이유 확인
        failure_errors = [r["error"] for r in results if not r["success"]]
        assert any("재고가 부족" in e for e in failure_errors), f"재고 부족 에러: {failure_errors}"


# =============================================================================
# B. 상태 전이 테스트 (State Transition Tests)
# =============================================================================


@pytest.mark.django_db(transaction=True)
@pytest.mark.concurrency
@pytest.mark.return_race
class TestApproveRejectConcurrency:
    """
    상태 전이 동시성: 승인/거부 동시 요청

    Purpose:
        동일 Return에 대해 승인과 거부가 동시에 요청될 때 하나만 성공
    """

    def test_concurrent_approve_same_return_only_one_succeeds(self):
        """
        Purpose:
            동일 Return 2회 동시 승인 요청 시 1회만 성공
        Scenario:
            Return 1건 requested 상태, 2개 스레드 동시 approve 호출
        Expected:
            1개 성공, 1개 상태 오류
        """
        # Arrange
        return_obj = ReturnFactory.requested()
        return_id = return_obj.id

        def call_approve(ret_id: int) -> dict:
            close_db_connection()
            try:
                ret = Return.objects.get(id=ret_id)
                result = ReturnService.approve_return(ret)
                return {"success": True, "status": result.status}
            except ValueError as e:
                return {"success": False, "error": str(e)}
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)}"}

        # Act
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(call_approve, return_id) for _ in range(2)]
            results = [f.result() for f in as_completed(futures)]

        # Assert
        success_count = sum(1 for r in results if r["success"])
        assert success_count == 1, f"1개만 성공. 실제: {success_count}"

        return_obj.refresh_from_db()
        assert return_obj.status == "approved"

    def test_concurrent_approve_and_reject_mutually_exclusive(self):
        """
        Purpose:
            동일 Return에 승인과 거부가 동시 요청 시 하나만 성공
        Scenario:
            Return 1건 requested 상태, 승인/거부 동시 요청
        Expected:
            둘 중 하나만 성공, 상태는 approved 또는 rejected
        """
        # Arrange
        return_obj = ReturnFactory.requested()
        return_id = return_obj.id
        results = []

        def call_approve():
            close_db_connection()
            try:
                ret = Return.objects.get(id=return_id)
                result = ReturnService.approve_return(ret)
                results.append({"action": "approve", "success": True, "status": result.status})
            except Exception as e:
                results.append({"action": "approve", "success": False, "error": str(e)})

        def call_reject():
            close_db_connection()
            try:
                ret = Return.objects.get(id=return_id)
                result = ReturnService.reject_return(ret, reason="테스트 거부")
                results.append({"action": "reject", "success": True, "status": result.status})
            except Exception as e:
                results.append({"action": "reject", "success": False, "error": str(e)})

        # Act
        with ThreadPoolExecutor(max_workers=2) as executor:
            executor.submit(call_approve)
            executor.submit(call_reject)
            executor.shutdown(wait=True)

        # Assert
        success_count = sum(1 for r in results if r["success"])
        assert success_count == 1, f"1개만 성공. 실제: {success_count}"

        return_obj.refresh_from_db()
        assert return_obj.status in ["approved", "rejected"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.concurrency
@pytest.mark.return_race
class TestConfirmReceiveConcurrency:
    """
    상태 전이 동시성: 수령 확인 동시 요청

    Purpose:
        동일 Return에 대해 수령 확인이 동시에 요청될 때 하나만 성공
    """

    def test_concurrent_confirm_receive_same_return_only_one_succeeds(self):
        """
        Purpose:
            동일 Return 2회 동시 수령 확인 요청 시 1회만 성공
        Scenario:
            Return 1건 shipping 상태, 2개 스레드 동시 confirm_receive 호출
        Expected:
            1개 성공, 1개 상태 오류
        """
        # Arrange
        return_obj = ReturnFactory.shipping()
        return_id = return_obj.id

        def call_confirm_receive(ret_id: int) -> dict:
            close_db_connection()
            try:
                ret = Return.objects.get(id=ret_id)
                result = ReturnService.confirm_receive_return(ret)
                return {"success": True, "status": result.status}
            except ValueError as e:
                return {"success": False, "error": str(e)}
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)}"}

        # Act
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(call_confirm_receive, return_id) for _ in range(2)]
            results = [f.result() for f in as_completed(futures)]

        # Assert
        success_count = sum(1 for r in results if r["success"])
        assert success_count == 1, f"1개만 성공. 실제: {success_count}"

        return_obj.refresh_from_db()
        assert return_obj.status == "received"


# =============================================================================
# C. 서로 다른 Return 동시 처리 테스트
# =============================================================================


@pytest.mark.django_db(transaction=True)
@pytest.mark.concurrency
@pytest.mark.return_race
class TestDifferentReturnsConcurrency:
    """
    서로 다른 Return 동시 처리

    Purpose:
        서로 다른 Return에 대한 동시 요청은 모두 성공
    """

    def test_concurrent_complete_refund_different_returns_all_succeed(self):
        """
        Purpose:
            서로 다른 Return 2개 동시 환불 시 모두 성공
        Scenario:
            동일 사용자 2개 Return, 각각 received 상태, 2개 스레드 동시 환불
        Expected:
            둘 다 성공, 각각의 포인트 처리 정확
        """
        # Arrange
        user = UserFactory(points=10000)

        # Return 1
        product1 = ProductFactory(stock=10)
        order1 = OrderFactory.delivered(user=user, earned_points=100)
        order_item1 = OrderItemFactory(order=order1, product=product1, quantity=1)
        PointHistoryFactory.earn(
            user=user,
            points=100,
            balance=10000,
            order=order1,
            expires_at=timezone.now() + timedelta(days=365),
        )
        return_obj1 = ReturnFactory.received(type="refund", order=order1, user=user)
        ReturnItemFactory(return_request=return_obj1, order_item=order_item1, quantity=1)
        return_obj1.refund_amount = Decimal("10000")
        return_obj1.save()
        PaymentFactory(order=order1, status="done", payment_key="test_key_1")

        # Return 2
        product2 = ProductFactory(stock=10)
        order2 = OrderFactory.delivered(user=user, earned_points=200)
        order_item2 = OrderItemFactory(order=order2, product=product2, quantity=1)
        PointHistoryFactory.earn(
            user=user,
            points=200,
            balance=10000,
            order=order2,
            expires_at=timezone.now() + timedelta(days=365),
        )
        return_obj2 = ReturnFactory.received(type="refund", order=order2, user=user)
        ReturnItemFactory(return_request=return_obj2, order_item=order_item2, quantity=1)
        return_obj2.refund_amount = Decimal("10000")
        return_obj2.save()
        PaymentFactory(order=order2, status="done", payment_key="test_key_2")

        initial_points = user.points

        def call_complete_refund(ret_id: int) -> dict:
            close_db_connection()
            try:
                ret = Return.objects.get(id=ret_id)
                ReturnService.complete_refund(ret)
                return {"success": True, "return_id": ret_id}
            except Exception as e:
                return {"success": False, "error": str(e)}

        # Act
        with patch(TOSS_CANCEL, side_effect=_toss_cancel), ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(call_complete_refund, return_obj1.id),
                executor.submit(call_complete_refund, return_obj2.id),
            ]
            results = [f.result() for f in as_completed(futures)]

        # Assert
        success_count = sum(1 for r in results if r["success"])
        assert success_count == 2, f"둘 다 성공. 실제: {success_count}"

        # 포인트 정합성 (300P 차감)
        user.refresh_from_db()
        assert user.points == initial_points - 100 - 200

        # cancel_deduct 이력 2개
        cancel_count = PointHistory.objects.filter(user=user, type="cancel_deduct").count()
        assert cancel_count == 2


# =============================================================================
# D. 락 순서 테스트 (Lock Order Tests)
# =============================================================================


def _exchange(return_id: int) -> None:
    ReturnService.complete_exchange(
        Return.objects.get(id=return_id),
        exchange_tracking_number="123456789012",
        exchange_shipping_company="CJ대한통운",
    )


def _refund(return_id: int) -> None:
    ReturnService.complete_refund(Return.objects.get(id=return_id))


def _received_exchange(returned: Product, exchanged: Product) -> Return:
    """returned 를 돌려받고 exchanged 를 보내는 교환 (반품 도착 상태)"""
    order = OrderFactory.delivered()
    order_item = OrderItemFactory(order=order, product=returned, quantity=1)
    return_obj = ReturnFactory.received(type="exchange", order=order, exchange_product=exchanged)
    ReturnItemFactory(return_request=return_obj, order_item=order_item, quantity=1)
    return return_obj


def _received_refund(products: list[Product]) -> Return:
    """products 순서대로 반품 상품을 담은 환불 (반품 도착 상태, 현금과 포인트 이동 없음)"""
    order = OrderFactory.delivered()
    return_obj = ReturnFactory.received(type="refund", order=order)
    for product in products:
        order_item = OrderItemFactory(order=order, product=product, quantity=1)
        ReturnItemFactory(return_request=return_obj, order_item=order_item, quantity=1)
    return return_obj


def _run_together(*functions) -> list[str]:
    """함수들을 같은 순간에 시작하고, 난 예외를 문자열로 모은다"""
    barrier = threading.Barrier(len(functions))

    def run(function) -> str | None:
        close_db_connection()
        try:
            barrier.wait(timeout=30)
            function()
            return None
        except Exception as e:
            return f"{type(e).__name__}: {e}"
        finally:
            close_db_connection()

    with ThreadPoolExecutor(max_workers=len(functions)) as executor:
        return [error for error in executor.map(run, functions) if error]


@pytest.mark.django_db(transaction=True)
@pytest.mark.concurrency
@pytest.mark.return_race
class TestReturnProductLockOrder:
    """
    핵심 불변 조건: 교환과 환불도 상품 ID 순으로 상품을 잠근다

    Purpose:
        주문은 상품을 ID 순으로 잠근다. 교환이나 환불이 다른 순서로 잠그면
        주문과 서로 상대가 쥔 상품을 기다려 데드락이 난다
    Type:
        Core invariant test (must never fail)
    """

    ROUNDS = 10

    @pytest.mark.parametrize("kind", ["exchange", "refund"])
    def test_waits_for_lower_id_without_holding_higher_id(self, kind):
        """
        Purpose:
            ID가 작은 상품을 기다리는 동안 ID가 큰 상품을 쥐고 있지 않은지 검증
        Scenario:
            테스트가 작은 ID 상품을 잠근 채 교환/환불을 시작하고, 상대가 락 대기에 들어간 뒤
            큰 ID 상품을 NOWAIT로 잠가 본다
        Expected:
            NOWAIT 성공. 큰 ID부터 잠그는 코드라면 이미 잠겨 있어 실패한다
        """
        # Arrange - 교환은 큰 ID를 보내고 작은 ID를 돌려받고, 환불은 큰 ID를 먼저 담는다
        low, high = ProductFactory(stock=10), ProductFactory(stock=10)
        assert low.pk < high.pk, "상품 ID 순서를 전제로 하는 테스트"
        if kind == "exchange":
            return_id, complete = _received_exchange(returned=low, exchanged=high).id, _exchange
        else:
            return_id, complete = _received_refund([high, low]).id, _refund

        started: dict[str, int] = {}
        errors: list[str] = []

        def run():
            close_db_connection()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    started["pid"] = cursor.fetchone()[0]
                complete(return_id)
            except Exception as e:
                errors.append(f"{type(e).__name__}: {e}")
            finally:
                close_db_connection()

        def is_waiting_for_lock() -> bool:
            if "pid" not in started:
                return False
            with connection.cursor() as cursor:
                cursor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [started["pid"]])
                return cursor.fetchone()[0]

        # Act
        worker = threading.Thread(target=run)
        high_was_free = True
        with transaction.atomic():
            Product.objects.select_for_update().get(pk=low.pk)
            worker.start()
            deadline = time.monotonic() + 10
            while not (waiting := is_waiting_for_lock()) and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            try:
                with transaction.atomic():
                    Product.objects.select_for_update(nowait=True).get(pk=high.pk)
            except DatabaseError:
                high_was_free = False
        worker.join(timeout=30)

        # Assert
        assert waiting, f"작은 ID 상품의 락을 기다려야 함. 오류: {errors}"
        assert high_was_free, "작은 ID를 기다리면서 큰 ID 상품을 이미 잠그고 있음"
        assert not errors, errors

    def test_exchange_and_order_do_not_deadlock(self):
        """
        Purpose:
            교환과 두 상품 주문이 동시에 들어와도 데드락 없이 재고가 맞는지 검증
        Scenario:
            교환: 작은 ID를 돌려받고 큰 ID를 보냄 / 주문: 두 상품을 1개씩, 10회 반복
        Expected:
            오류 0건. 작은 ID 재고는 그대로(+1 -1), 큰 ID 재고는 회차마다 2개 감소
        """
        low, high = ProductFactory(stock=100), ProductFactory(stock=100)
        assert low.pk < high.pk, "상품 ID 순서를 전제로 하는 테스트"

        errors = []
        for _ in range(self.ROUNDS):
            return_id = _received_exchange(returned=low, exchanged=high).id
            cart = CartFactory.with_items([high, low])
            order = OrderFactory(user=cart.user)

            def place_order(order=order, cart=cart):
                with transaction.atomic():
                    OrderService._create_order_items_and_decrease_stock(order, cart)

            errors += _run_together(lambda return_id=return_id: _exchange(return_id), place_order)

        low.refresh_from_db()
        high.refresh_from_db()
        assert not errors, f"{len(errors)}건 실패: {errors[0][:200]}"
        assert (low.stock, high.stock) == (100, 100 - 2 * self.ROUNDS)

    def test_refunds_in_opposite_order_do_not_deadlock(self):
        """
        Purpose:
            같은 두 상품을 반대 순서로 담은 환불 두 건이 동시에 끝나도 데드락이 없는지 검증
        Scenario:
            환불 A: 작은 ID, 큰 ID 순 / 환불 B: 큰 ID, 작은 ID 순, 10회 반복
        Expected:
            오류 0건, 두 상품 재고 모두 회차마다 2개 증가
        """
        low, high = ProductFactory(stock=0), ProductFactory(stock=0)

        errors = []
        for _ in range(self.ROUNDS):
            first, second = _received_refund([low, high]).id, _received_refund([high, low]).id
            errors += _run_together(
                lambda first=first: _refund(first),
                lambda second=second: _refund(second),
            )

        low.refresh_from_db()
        high.refresh_from_db()
        assert not errors, f"{len(errors)}건 실패: {errors[0][:200]}"
        assert (low.stock, high.stock) == (2 * self.ROUNDS, 2 * self.ROUNDS)

    def test_exchange_for_same_product_keeps_stock(self):
        """
        Purpose:
            같은 상품으로 바꾸는 교환에서 재고가 한 번 빠지고 한 번 돌아오는지 검증
        Expected:
            재고 그대로
        """
        product = ProductFactory(stock=5)

        _exchange(_received_exchange(returned=product, exchanged=product).id)

        product.refresh_from_db()
        assert product.stock == 5
