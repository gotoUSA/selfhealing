"""예상하지 못한 예외의 공통 응답"""

from __future__ import annotations

import logging

from rest_framework import status
from rest_framework.response import Response


def unexpected_error_response(logger: logging.Logger, error: str, message: str) -> Response:
    """
    예상하지 못한 예외의 500 응답 (except 블록 안에서 부른다)

    예외 내용에는 DB 주소나 SQL 이 들어갈 수 있어 서버 로그에만 남기고, 응답에는 정해진 문구만 보낸다.
    """
    logger.exception(error)
    return Response({"error": error, "message": message}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
