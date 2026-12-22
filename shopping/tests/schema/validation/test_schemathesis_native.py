# test_schemathesis_native.py
# 상태 코드와 응답의 기본 형태를 손으로 확인하는 테스트

import json

import pytest
from rest_framework import status


@pytest.mark.schema
@pytest.mark.django_db
class TestSchemathesisNativeValidation:
    """
    응답의 기본 형태를 손으로 확인합니다. OpenAPI 스키마와는 대조하지 않습니다.

    확인하는 것:
    - 200 또는 401 응답이 JSON인지
    - 최상위가 dict 또는 list인지 (목록 응답의 results는 list인지)
    - 401 응답이 비어 있지 않은 dict인지

    기대한 상태 코드가 아니면 그 경로는 확인하지 않고 넘어갑니다.
    성공 응답을 스키마와 대조하는 테스트는 contract/test_response_conformance.py에 있습니다.
    """

    def test_public_endpoints_schema_validation(self, openapi_schema, client, schema_test_product):
        """
        공개 엔드포인트의 200 응답이 dict 또는 list인지, results가 있으면 list인지 확인합니다.
        """
        # Arrange
        public_paths = ["/api/products/", "/api/categories/"]
        validation_errors = []

        for path in public_paths:
            # Act
            response = client.get(path)

            # Assert
            if response.status_code == status.HTTP_200_OK:
                try:
                    data = response.json()
                    if isinstance(data, dict):
                        if "results" in data:
                            assert isinstance(data["results"], list)
                    elif isinstance(data, list):
                        pass
                    else:
                        validation_errors.append(f"{path}: 예상치 못한 응답 타입")
                except json.JSONDecodeError:
                    validation_errors.append(f"{path}: JSON 파싱 실패")

        assert not validation_errors, f"스키마 검증 실패: {validation_errors}"

    def test_authenticated_endpoints_schema_validation(
        self, openapi_schema, client, auth_headers, schema_test_cart, schema_test_order
    ):
        """
        JWT 인증이 필요한 엔드포인트의 200 응답이 dict 또는 list인지 확인합니다.
        """
        # Arrange
        headers = {"HTTP_AUTHORIZATION": auth_headers["Authorization"]}
        authenticated_paths = [
            "/api/cart/",
            "/api/orders/",
            "/api/wishlist/",
            "/api/notifications/",
        ]
        validation_errors = []

        for path in authenticated_paths:
            # Act
            response = client.get(path, **headers)

            # Assert
            if response.status_code == status.HTTP_200_OK:
                try:
                    data = response.json()
                    if not isinstance(data, (dict, list)):
                        validation_errors.append(f"{path}: 응답이 dict/list가 아님")
                except json.JSONDecodeError:
                    validation_errors.append(f"{path}: JSON 파싱 실패")

        assert not validation_errors, f"스키마 검증 실패: {validation_errors}"

    def test_error_responses_schema_validation(self, openapi_schema, client):
        """
        인증 없이 부른 401 응답이 비어 있지 않은 dict인지 확인합니다.
        """
        # Arrange - 인증 없이 보호된 엔드포인트 접근
        protected_paths = ["/api/orders/", "/api/wishlist/"]
        validation_errors = []

        for path in protected_paths:
            # Act
            response = client.get(path)

            # Assert
            if response.status_code == status.HTTP_401_UNAUTHORIZED:
                try:
                    data = response.json()
                    if not isinstance(data, dict):
                        validation_errors.append(f"{path}: 에러 응답이 dict가 아님")
                    elif not data:
                        validation_errors.append(f"{path}: 에러 응답이 비어있음")
                except json.JSONDecodeError:
                    validation_errors.append(f"{path}: JSON 파싱 실패")

        assert not validation_errors, f"에러 응답 스키마 검증 실패: {validation_errors}"
