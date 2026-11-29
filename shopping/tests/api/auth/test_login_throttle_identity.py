"""
로그인 속도 제한의 식별자 — nginx 뒤에서 X-Forwarded-For 값을 바꿔도 같은 클라이언트

API 테스트 설정은 DummyCache 에 비율 10000/분이라 스로틀이 꺼져 있다. 여기서만 LocMemCache 와
운영 비율(3/분)로 켠다. nginx 는 들어온 X-Forwarded-For 뒤에 자기가 본 주소를 이어 붙이므로
($proxy_add_x_forwarded_for) 믿을 수 있는 건 끝의 값뿐이다. 헤더 전체를 식별자로 쓰면
클라이언트가 앞부분을 바꿀 때마다 새 클라이언트가 되어 제한이 풀린다.

로그인 상태와도 상관없이 센다. 익명만 세면 자기 계정 토큰을 붙인 요청은 제한을 받지 않아,
남의 계정 비밀번호를 횟수 제한 없이 넣어 볼 수 있다.
"""

import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken
from shopping.throttles import LoginRateThrottle, PasswordResetRateThrottle, RegisterRateThrottle

TEST_CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "test-login-throttle-identity",
    }
}

# nginx 가 본 클라이언트 주소 — nginx 가 헤더 끝에 붙인다
CLIENT_SEEN_BY_NGINX = "203.0.113.7"


@pytest.fixture(autouse=True)
def login_limit_on(settings, monkeypatch):
    settings.CACHES = TEST_CACHES
    monkeypatch.setattr(
        LoginRateThrottle,
        "THROTTLE_RATES",
        {**LoginRateThrottle.THROTTLE_RATES, "login": "3/min"},
    )
    cache.clear()
    yield
    cache.clear()


def _attempt(client, forwarded_for=None):
    extra = {"HTTP_X_FORWARDED_FOR": forwarded_for} if forwarded_for else {}
    return client.post(
        reverse("auth-login"),
        {"username": "nobody", "password": "wrong-password"},
        format="json",
        **extra,
    )


@pytest.mark.django_db
class TestLoginThrottleIdentity:
    """3번 틀리면 4번째는 429 — 헤더 앞부분을 바꿔도"""

    def test_rotating_forwarded_for_does_not_reset_the_limit(self):
        client = APIClient()

        codes = [_attempt(client, f"10.9.0.{i}, {CLIENT_SEEN_BY_NGINX}").status_code for i in range(4)]

        assert codes[:3] == [status.HTTP_400_BAD_REQUEST] * 3
        assert codes[3] == status.HTTP_429_TOO_MANY_REQUESTS

    def test_different_clients_behind_the_proxy_are_limited_separately(self):
        client = APIClient()
        for _ in range(3):
            _attempt(client, "198.51.100.1")

        assert _attempt(client, "198.51.100.1").status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert _attempt(client, "198.51.100.2").status_code == status.HTTP_400_BAD_REQUEST

    def test_request_without_forwarded_for_is_limited_by_socket_address(self):
        client = APIClient()

        codes = [_attempt(client).status_code for _ in range(4)]

        assert codes[3] == status.HTTP_429_TOO_MANY_REQUESTS

    def test_attempts_with_own_access_token_are_still_limited(self, user):
        """자기 계정 토큰을 붙이고 남의 계정으로 로그인을 시도해도 4번째는 429"""
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")

        codes = [_attempt(client, CLIENT_SEEN_BY_NGINX).status_code for _ in range(4)]

        assert codes[:3] == [status.HTTP_400_BAD_REQUEST] * 3
        assert codes[3] == status.HTTP_429_TOO_MANY_REQUESTS


@pytest.mark.django_db
@pytest.mark.parametrize("throttle_class", [LoginRateThrottle, RegisterRateThrottle, PasswordResetRateThrottle])
def test_auth_endpoint_throttles_count_logged_in_requests_by_client_address(throttle_class, user):
    """로그인·회원가입·비밀번호 재설정 제한은 로그인한 요청도 클라이언트 주소로 센다"""
    django_request = APIRequestFactory().post("/", HTTP_X_FORWARDED_FOR=CLIENT_SEEN_BY_NGINX)
    force_authenticate(django_request, user=user)
    request = APIView().initialize_request(django_request)

    cache_key = throttle_class().get_cache_key(request, None)

    assert cache_key == f"throttle_{throttle_class.scope}_{CLIENT_SEEN_BY_NGINX}"
