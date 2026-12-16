"""데이터 모델과 값 검증 함수.

모델은 불변(frozen) dataclass로 정의해 저장소/서비스 사이에서
의도치 않은 변경이 일어나지 않도록 한다. 수정은 dataclasses.replace로
새 객체를 만들어 수행한다.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any

from .errors import ValidationError

DATE_FORMAT = "%Y-%m-%d"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_TX_ID_RE = re.compile(r"^TX-(\d+)$")
_RC_ID_RE = re.compile(r"^RC-(\d+)$")

MAX_AMOUNT = 10**15
MAX_CATEGORY_LEN = 30
MAX_MEMO_LEN = 200
MAX_TAG_LEN = 30


class TransactionType(str, Enum):
    """거래 타입. 문자열 값 그대로 저장된다."""

    INCOME = "income"
    EXPENSE = "expense"

    @classmethod
    def parse(cls, raw: str) -> TransactionType:
        value = raw.strip().lower()
        for member in cls:
            if member.value == value:
                return member
        raise ValidationError(
            f"허용되지 않은 타입입니다: '{raw}'",
            "income 또는 expense 중 하나를 입력하세요.",
        )


# ---------------------------------------------------------------------------
# 값 검증/변환 함수 (CLI, 대화형 입력, CSV import가 모두 같은 규칙을 공유)
# ---------------------------------------------------------------------------


def parse_date(raw: str) -> date:
    """YYYY-MM-DD 형식의 실제 존재하는 날짜만 허용한다."""
    value = raw.strip()
    if not _DATE_RE.match(value):
        raise ValidationError(
            f"날짜 형식이 올바르지 않습니다 (YYYY-MM-DD): '{raw}'", "예: 2024-01-15"
        )
    try:
        return datetime.strptime(value, DATE_FORMAT).date()
    except ValueError:
        raise ValidationError(
            f"존재하지 않는 날짜입니다: '{raw}'", "월은 01~12, 일은 해당 월의 범위 안이어야 합니다. 예: 2024-01-15"
        ) from None


def parse_month(raw: str) -> str:
    """YYYY-MM 형식의 월 문자열을 검증해 정규화된 문자열로 돌려준다."""
    value = raw.strip()
    if not _MONTH_RE.match(value):
        raise ValidationError(f"월 형식이 올바르지 않습니다 (YYYY-MM): '{raw}'", "예: 2024-01")
    year, month = int(value[:4]), int(value[5:])
    if year < 1:
        raise ValidationError(f"존재하지 않는 연도입니다: '{raw}'", "연도는 0001 이상이어야 합니다. 예: 2024-01")
    if not 1 <= month <= 12:
        raise ValidationError(f"존재하지 않는 월입니다: '{raw}'", "월은 01~12 범위여야 합니다. 예: 2024-01")
    return value


def month_range(month: str) -> tuple[date, date]:
    """YYYY-MM의 첫날과 마지막 날을 돌려준다."""
    year, mon = int(month[:4]), int(month[5:])
    last_day = calendar.monthrange(year, mon)[1]
    return date(year, mon, 1), date(year, mon, last_day)


def parse_amount(raw: str | int) -> int:
    """양의 정수 금액만 허용한다. 천 단위 구분 쉼표(15,000)는 허용한다."""
    if isinstance(raw, bool):  # bool은 int의 하위 타입이므로 명시적으로 거부
        raise ValidationError("금액은 숫자여야 합니다.", "예: 15000")
    if isinstance(raw, int):
        value = raw
    else:
        text = raw.strip().replace(",", "")
        if not re.fullmatch(r"-?[0-9]+", text):
            raise ValidationError(
                f"금액은 양의 정수여야 합니다: '{raw}'", "숫자만 입력하세요(소수점 불가). 예: 15000"
            )
        value = int(text)
    if value <= 0:
        raise ValidationError(f"금액은 0보다 커야 합니다: {value}", "양수 금액을 입력하세요. 예: 15000")
    if value > MAX_AMOUNT:
        raise ValidationError(f"금액이 너무 큽니다: {value}", f"{MAX_AMOUNT:,} 이하로 입력하세요.")
    return value


def normalize_category(raw: str) -> str:
    """카테고리명을 정규화(앞뒤 공백 제거, 소문자)하고 형식을 검증한다."""
    value = raw.strip().lower()
    if not value:
        raise ValidationError("카테고리명이 비어 있습니다.", "예: food")
    if len(value) > MAX_CATEGORY_LEN:
        raise ValidationError(
            f"카테고리명이 너무 깁니다 ({len(value)}자).", f"{MAX_CATEGORY_LEN}자 이하로 입력하세요."
        )
    if any(ch in value for ch in ",|\t\r\n"):
        raise ValidationError(
            f"카테고리명에 사용할 수 없는 문자가 있습니다: '{raw}'", "쉼표(,), 세로선(|), 탭, 줄바꿈은 사용할 수 없습니다."
        )
    return value


def normalize_memo(raw: str | None) -> str:
    value = (raw or "").strip()
    if any(ch in value for ch in "\r\n"):
        raise ValidationError("메모에는 줄바꿈을 넣을 수 없습니다.", "한 줄로 입력하세요.")
    if len(value) > MAX_MEMO_LEN:
        raise ValidationError(f"메모가 너무 깁니다 ({len(value)}자).", f"{MAX_MEMO_LEN}자 이하로 입력하세요.")
    return value


def parse_tags(raw: str | None) -> tuple[str, ...]:
    """쉼표 구분 문자열을 태그 튜플로 변환한다. 빈 값/중복은 제거하고 순서는 유지한다."""
    if not raw:
        return ()
    tags: list[str] = []
    for part in raw.split(","):
        tag = part.strip().lower()
        if not tag:
            continue
        if len(tag) > MAX_TAG_LEN:
            raise ValidationError(f"태그가 너무 깁니다: '{tag}'", f"태그는 {MAX_TAG_LEN}자 이하로 입력하세요.")
        if any(ch in tag for ch in "|\t\r\n"):
            raise ValidationError(f"태그에 사용할 수 없는 문자가 있습니다: '{tag}'", "세로선(|), 탭, 줄바꿈은 사용할 수 없습니다.")
        if tag not in tags:
            tags.append(tag)
    return tuple(tags)


def parse_tx_id(raw: str) -> str:
    """거래 id를 정규화한다. 'TX-12', 'tx-000012', '12' 모두 TX-000012로 해석한다."""
    value = raw.strip().upper()
    if value.isdigit():
        value = f"TX-{value}"
    match = _TX_ID_RE.match(value)
    if not match:
        raise ValidationError(f"거래 id 형식이 올바르지 않습니다: '{raw}'", "예: TX-000012 (list 명령으로 id를 확인하세요)")
    return format_tx_id(int(match.group(1)))


def format_tx_id(seq: int) -> str:
    return f"TX-{seq:06d}"


def tx_id_seq(tx_id: str) -> int:
    match = _TX_ID_RE.match(tx_id)
    return int(match.group(1)) if match else 0


def parse_recurring_id(raw: str) -> str:
    value = raw.strip().upper()
    if value.isdigit():
        value = f"RC-{value}"
    match = _RC_ID_RE.match(value)
    if not match:
        raise ValidationError(f"반복 내역 id 형식이 올바르지 않습니다: '{raw}'", "예: RC-0001 (recurring list로 확인)")
    return format_recurring_id(int(match.group(1)))


def format_recurring_id(seq: int) -> str:
    return f"RC-{seq:04d}"


def recurring_id_seq(rc_id: str) -> int:
    match = _RC_ID_RE.match(rc_id)
    return int(match.group(1)) if match else 0


def _require(data: dict[str, Any], key: str) -> Any:
    if key not in data:
        raise ValidationError(f"필수 필드 '{key}'가 없습니다.")
    return data[key]


# ---------------------------------------------------------------------------
# 모델
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Transaction:
    """거래 내역 1건."""

    id: str
    type: TransactionType
    date: date
    amount: int
    category: str
    memo: str = ""
    tags: tuple[str, ...] = ()

    @property
    def month(self) -> str:
        return self.date.strftime("%Y-%m")

    @property
    def sort_key(self) -> tuple[date, int]:
        """최신순 정렬 키: 날짜, 같은 날짜면 나중에 등록된(id가 큰) 거래가 먼저."""
        return (self.date, tx_id_seq(self.id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type.value,
            "date": self.date.strftime(DATE_FORMAT),
            "amount": self.amount,
            "category": self.category,
            "memo": self.memo,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Transaction:
        tags_raw = data.get("tags") or []
        if isinstance(tags_raw, str):
            tags = parse_tags(tags_raw)
        else:
            tags = parse_tags(",".join(str(t) for t in tags_raw))
        return cls(
            id=parse_tx_id(str(_require(data, "id"))),
            type=TransactionType.parse(str(_require(data, "type"))),
            date=parse_date(str(_require(data, "date"))),
            amount=parse_amount(_require(data, "amount")),
            category=normalize_category(str(_require(data, "category"))),
            memo=normalize_memo(data.get("memo")),
            tags=tags,
        )


@dataclass(frozen=True, slots=True)
class TransactionDraft:
    """id가 부여되기 전의 거래 입력값 (add/import/recurring에서 사용)."""

    type: TransactionType
    date: date
    amount: int
    category: str
    memo: str = ""
    tags: tuple[str, ...] = ()

    def with_id(self, tx_id: str) -> Transaction:
        return Transaction(
            id=tx_id,
            type=self.type,
            date=self.date,
            amount=self.amount,
            category=self.category,
            memo=self.memo,
            tags=self.tags,
        )


@dataclass(frozen=True, slots=True)
class Budget:
    """월 예산."""

    month: str
    amount: int

    def to_dict(self) -> dict[str, Any]:
        return {"month": self.month, "amount": self.amount}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Budget:
        return cls(
            month=parse_month(str(_require(data, "month"))),
            amount=parse_amount(_require(data, "amount")),
        )


@dataclass(frozen=True, slots=True)
class Category:
    """카테고리."""

    name: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Category:
        return cls(name=normalize_category(str(_require(data, "name"))))


@dataclass(frozen=True, slots=True)
class RecurringRule:
    """반복 내역 규칙 (월급/월세 등). 매월 day일에 거래를 생성한다."""

    id: str
    type: TransactionType
    day: int
    amount: int
    category: str
    memo: str = ""
    tags: tuple[str, ...] = ()
    applied_months: tuple[str, ...] = field(default=())

    def date_in(self, month: str) -> date:
        """해당 월의 생성 날짜. 31일 규칙이 2월이면 말일로 맞춘다."""
        first, last = month_range(month)
        return first.replace(day=min(self.day, last.day))

    def draft_for(self, month: str) -> TransactionDraft:
        return TransactionDraft(
            type=self.type,
            date=self.date_in(month),
            amount=self.amount,
            category=self.category,
            memo=self.memo,
            tags=self.tags,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type.value,
            "day": self.day,
            "amount": self.amount,
            "category": self.category,
            "memo": self.memo,
            "tags": list(self.tags),
            "applied_months": list(self.applied_months),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecurringRule:
        return cls(
            id=parse_recurring_id(str(_require(data, "id"))),
            type=TransactionType.parse(str(_require(data, "type"))),
            day=parse_day(_require(data, "day")),
            amount=parse_amount(_require(data, "amount")),
            category=normalize_category(str(_require(data, "category"))),
            memo=normalize_memo(data.get("memo")),
            tags=parse_tags(",".join(str(t) for t in data.get("tags") or [])),
            applied_months=tuple(parse_month(str(m)) for m in data.get("applied_months") or []),
        )


def parse_day(raw: str | int) -> int:
    """반복 내역의 날짜(1~31)."""
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ValidationError(f"일(day)은 숫자여야 합니다: '{raw}'", "1~31 사이 숫자를 입력하세요. 예: 25") from None
    if not 1 <= value <= 31:
        raise ValidationError(f"일(day)은 1~31 사이여야 합니다: {value}", "말일 기준이면 31을 입력하세요(짧은 달은 말일로 조정).")
    return value
