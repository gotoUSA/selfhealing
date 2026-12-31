"""
반품 완료 API 의 오류 응답 테스트

판매자가 알아야 하는 거절 사유(금액 초과, 재고 부족 등)는 400 으로 그대로 알려 주고,
예상하지 못한 예외의 내용은 서버 로그에만 남긴다.
"""

from django.db import OperationalError
from django.urls import reverse

import pytest
from rest_framework import status

from shopping.models import Return
from shopping.models.return_request import ReturnItem
from shopping.services.return_service import ReturnService

INTERNAL_DETAIL = 'connection to server at "db.internal" (10.0.0.5), port 5432 failed'


@pytest.fixture
def received_refund(user, order):
    """반품이 도착해 환불만 남은 상태"""
    ret = Return.objects.create(order=order, user=user, type="refund", reason="change_of_mind", status="received")
    item = order.order_items.get()
    ReturnItem.objects.create(
        return_request=ret, order_item=item, quantity=1, product_name=item.product_name, product_price=item.price
    )
    return ret


def _complete(api_client, seller_user, return_obj):
    api_client.force_authenticate(user=seller_user)
    return api_client.post(reverse("seller-return-complete", kwargs={"pk": return_obj.pk}), {}, format="json")


@pytest.mark.django_db
class TestReturnCompleteErrors:
    @pytest.mark.parametrize("error", [OperationalError(INTERNAL_DETAIL), ValueError(INTERNAL_DETAIL)])
    def test_unexpected_error_detail_is_not_sent(self, error, api_client, seller_user, received_refund, mocker):
        mocker.patch.object(ReturnService, "complete_refund", side_effect=error)

        response = _complete(api_client, seller_user, received_refund)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "db.internal" not in response.content.decode()
        assert response.data["message"]

    def test_rejection_reason_is_still_sent(self, api_client, seller_user, received_refund):
        """결제 기록이 없는 주문의 환불은 이유와 함께 거절한다"""
        Return.objects.filter(pk=received_refund.pk).update(refund_amount=10000)

        response = _complete(api_client, seller_user, received_refund)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "결제 정보가 없어" in response.data["message"]
