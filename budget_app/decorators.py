"""공통 관심사(예외 처리 / 실행 로그 / 실행 시간 측정) 데코레이터.

명령 핸들러는 '무엇을 할지'만 작성하고, 아래 데코레이터가
'실패하면 어떻게 보여줄지', '무엇을 기록할지', '얼마나 걸렸는지'를 맡는다.

적용 순서 (cli.py):
    @handle_errors      # 가장 바깥: 어떤 예외든 [오류]/[힌트] + 종료 코드로 변환
    @log_execution      # 시작/성공/실패를 app.log에 기록
    @timed              # 실행 시간 측정 (-verbose 시 화면에도 출력)
    def cmd_xxx(...)
"""

from __future__ import annotations

import functools
import json
import logging
import sys
import time
from collections.abc import Callable
from typing import ParamSpec, TypeVar

from .errors import AppError

P = ParamSpec("P")
R = TypeVar("R")

logger = logging.getLogger("budget_app")

EXIT_OK = 0
EXIT_INTERRUPTED = 130
EXIT_UNEXPECTED = 70


def print_error(message: str, hint: str | None = None) -> None:
    """오류를 '원인 + 해결 힌트' 형식으로 stderr에 출력한다."""
    print(f"[오류] {message}", file=sys.stderr)
    if hint:
        print(f"[힌트] {hint}", file=sys.stderr)


def handle_errors(func: Callable[P, int | None]) -> Callable[P, int]:
    """예외를 스택트레이스 대신 사용자 메시지로 바꾸고 종료 코드를 돌려준다.

    - 정상 종료: 0 (핸들러가 None을 반환해도 0)
    - AppError: 해당 오류 클래스의 exit_code
    - 파일/권한 오류: 원인과 해결 힌트를 붙여 5
    - Ctrl+C / 입력 종료: 130
    - 그 외 예상하지 못한 오류: 70 (상세 내용은 로그 파일에만 기록)
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> int:
        try:
            result = func(*args, **kwargs)
            return EXIT_OK if result is None else result
        except AppError as exc:
            print_error(exc.message, exc.hint)
            return exc.exit_code
        except KeyboardInterrupt:
            print(file=sys.stderr)
            print_error("사용자가 작업을 중단했습니다.", "저장되지 않은 입력은 반영되지 않았습니다.")
            return EXIT_INTERRUPTED
        except PermissionError as exc:
            print_error(f"파일 접근 권한이 없습니다: {exc.filename}", "파일이 다른 프로그램에서 열려 있지 않은지, 쓰기 권한이 있는지 확인하세요.")
            return 5
        except FileNotFoundError as exc:
            print_error(f"파일을 찾을 수 없습니다: {exc.filename}", "경로를 다시 확인하세요.")
            return 5
        except OSError as exc:
            print_error(f"파일 처리 중 오류가 발생했습니다: {exc.strerror or exc}", "디스크 공간과 경로(-data-dir)를 확인하세요.")
            return 5
        except json.JSONDecodeError as exc:
            print_error(f"저장 데이터 형식이 올바르지 않습니다: {exc.msg}", "backup restore로 복구하거나 해당 파일을 확인하세요.")
            return 5
        except Exception as exc:  # noqa: BLE001 - 최후 방어선: 스택트레이스 노출 금지
            logger.exception("예상하지 못한 오류")
            print_error(f"예상하지 못한 오류가 발생했습니다: {type(exc).__name__}: {exc}", "data 폴더의 app.log에 상세 내용이 기록되었습니다.")
            return EXIT_UNEXPECTED

    return wrapper


def log_execution(func: Callable[P, R]) -> Callable[P, R]:
    """명령 실행의 시작/성공/실패를 로그에 남긴다."""

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        name = func.__name__
        logger.info("start %s", name)
        try:
            result = func(*args, **kwargs)
        except AppError as exc:
            logger.warning("fail %s: %s", name, exc.message)
            raise
        except BaseException as exc:
            logger.error("error %s: %s: %s", name, type(exc).__name__, exc)
            raise
        logger.info("done %s", name)
        return result

    return wrapper


def timed(func: Callable[P, R]) -> Callable[P, R]:
    """실행 시간을 측정해 로그에 기록한다. 실패해도 측정값을 남긴다."""

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        started = time.perf_counter()
        try:
            return func(*args, **kwargs)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.debug("elapsed %s: %.1fms", func.__name__, elapsed_ms)

    return wrapper
