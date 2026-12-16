"""사용자에게 '원인 + 해결 힌트'로 보여줄 예외 타입.

모든 예외는 AppError를 상속하며, 최상위 데코레이터(handle_errors)가
스택트레이스 대신 [오류]/[힌트] 형식으로 출력하고 종료 코드를 결정한다.
"""

from __future__ import annotations


class AppError(Exception):
    """사용자에게 노출되는 오류의 기본 클래스."""

    exit_code: int = 1

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class ValidationError(AppError):
    """입력값 검증 실패 (날짜 형식, 금액, 타입, 카테고리 등)."""

    exit_code = 2


class NotFoundError(AppError):
    """요청한 데이터(거래 id, 카테고리, 예산 등)가 존재하지 않음."""

    exit_code = 3


class ConflictError(AppError):
    """현재 상태와 충돌하는 요청 (중복 카테고리, 사용 중 카테고리 삭제 등)."""

    exit_code = 4


class StorageError(AppError):
    """저장 파일을 읽거나 쓰는 중 발생한 문제 (손상된 줄, 권한 등)."""

    exit_code = 5
