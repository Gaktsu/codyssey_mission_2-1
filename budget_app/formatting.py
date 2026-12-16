"""콘솔 출력 포맷터 (외부 라이브러리 없이 테이블 정렬).

한글/한자 같은 전각 문자는 터미널에서 2칸을 차지하므로
unicodedata.east_asian_width로 실제 표시 폭을 계산해 열을 맞춘다.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Literal

from .models import Transaction

Align = Literal["left", "right"]

MEMO_MAX_WIDTH = 24
TAGS_MAX_WIDTH = 20


def display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def truncate(text: str, max_width: int) -> str:
    """표시 폭 기준으로 자르고 말줄임표(…)를 붙인다."""
    if display_width(text) <= max_width:
        return text
    out = ""
    for ch in text:
        if display_width(out + ch) > max_width - 1:
            break
        out += ch
    return out + "…"


def pad(text: str, width: int, align: Align = "left") -> str:
    gap = max(0, width - display_width(text))
    return " " * gap + text if align == "right" else text + " " * gap


def render_table(headers: Sequence[str], rows: Sequence[Sequence[str]], aligns: Sequence[Align]) -> list[str]:
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(cell))
    sep = " | "

    def line(cells: Sequence[str], header: bool = False) -> str:
        parts = [pad(c, widths[i], "left" if header else aligns[i]) for i, c in enumerate(cells)]
        return sep.join(parts).rstrip()

    out = [line(headers, header=True), "-+-".join("-" * w for w in widths)]
    out.extend(line(row) for row in rows)
    return out


def money(amount: int) -> str:
    return f"{amount:,}원"


def transaction_table(transactions: Sequence[Transaction]) -> list[str]:
    headers = ("ID", "날짜", "타입", "카테고리", "금액", "메모", "태그")
    aligns: tuple[Align, ...] = ("left", "left", "left", "left", "right", "left", "left")
    rows = [
        (
            tx.id,
            tx.date.isoformat(),
            tx.type.value,
            tx.category,
            f"{tx.amount:,}",
            truncate(tx.memo, MEMO_MAX_WIDTH),
            truncate(",".join(tx.tags), TAGS_MAX_WIDTH),
        )
        for tx in transactions
    ]
    return render_table(headers, rows, aligns)


def describe(tx: Transaction) -> str:
    """한 줄 요약: 2024-01-15 expense food 15,000원 (점심)"""
    memo = f" ({tx.memo})" if tx.memo else ""
    return f"{tx.date.isoformat()} {tx.type.value} {tx.category} {money(tx.amount)}{memo}"


def usage_bar(pct: float, width: int = 20) -> str:
    filled = min(width, int(round(pct / 100 * width)))
    return "[" + "#" * filled + "." * (width - filled) + "]"
