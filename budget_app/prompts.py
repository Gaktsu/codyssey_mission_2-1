"""대화형 입력 (add, category add, recurring add 등).

잘못된 값은 [오류]/[힌트]를 보여주고 같은 항목을 다시 묻는다.
입력 스트림이 끝나면(EOF, 파이프 입력 소진) 무한 대기하지 않고 오류로 종료한다.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from .decorators import print_error
from .errors import AppError, ValidationError
from .models import normalize_category

T = TypeVar("T")

MAX_ATTEMPTS = 5


class InputClosedError(AppError):
    exit_code = 1


def read_line(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        print()
        raise InputClosedError("입력이 종료되어 작업을 중단했습니다.", "모든 항목을 입력하세요(대화형 입력).") from None


def ask(
    prompt: str,
    parse: Callable[[str], T],
    *,
    optional: bool = False,
    default: T | None = None,
) -> T | None:
    """값을 입력받아 parse로 검증한다. 실패하면 이유를 보여주고 다시 묻는다.

    optional=True이면 빈 입력 시 default를 돌려준다.
    """
    for _ in range(MAX_ATTEMPTS):
        raw = read_line(prompt)
        if not raw.strip():
            if optional:
                return default
            print_error("값을 입력해야 합니다.", "필수 항목입니다.")
            continue
        try:
            return parse(raw)
        except ValidationError as exc:
            print_error(exc.message, exc.hint)
    raise ValidationError(f"{MAX_ATTEMPTS}회 연속 잘못 입력해 작업을 취소했습니다.", "형식을 확인한 뒤 다시 실행하세요.")


def ask_required(prompt: str, parse: Callable[[str], T]) -> T:
    value = ask(prompt, parse)
    assert value is not None  # optional=False이면 None을 반환하지 않는다
    return value


def confirm(prompt: str) -> bool:
    answer = read_line(f"{prompt} (y/N): ").strip().lower()
    return answer in ("y", "yes", "ㅛ")


def ask_category(
    exists: Callable[[str], bool],
    names: Callable[[], list[str]],
    register: Callable[[str], str],
    prompt: str = "카테고리: ",
) -> str:
    """등록된 카테고리를 입력받는다. 없는 카테고리면 목록을 보여주고 등록 여부를 묻는다."""
    for _ in range(MAX_ATTEMPTS):
        name = ask_required(prompt, normalize_category)
        if exists(name):
            return name
        print_error(f"등록되지 않은 카테고리입니다: '{name}'", f"등록된 카테고리: {', '.join(names()) or '(없음)'}")
        if confirm(f"'{name}' 카테고리를 새로 등록할까요?"):
            registered = register(name)
            print(f"[저장 완료] category={registered}")
            return registered
    raise ValidationError(f"{MAX_ATTEMPTS}회 연속 잘못 입력해 작업을 취소했습니다.", "'category list'로 목록을 확인하세요.")
