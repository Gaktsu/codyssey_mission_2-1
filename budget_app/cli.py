"""CLI 계층: 명령행 파싱, 대화형 입력 연결, 결과 출력.

옵션 표기는 리눅스 표준에 맞춰 '-'로 통일한다 (예: -help, -limit, -month).
편의를 위해 같은 옵션의 '--' 표기(--limit 등)도 함께 받는다.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import NoReturn

from . import __version__
from . import formatting as fmt
from .decorators import handle_errors, log_execution, timed
from .errors import AppError, ValidationError
from .models import (
    TransactionDraft,
    TransactionType,
    normalize_category,
    normalize_memo,
    parse_amount,
    parse_date,
    parse_day,
    parse_month,
    parse_recurring_id,
    parse_tags,
    parse_tx_id,
)
from .prompts import ask, ask_category, ask_required, confirm
from .services import (
    BackupService,
    BudgetService,
    BudgetStatus,
    CategoryService,
    ImportExportService,
    RecurringService,
    ReportService,
    TransactionChanges,
    TransactionFilter,
    TransactionService,
)
from .storage import Storage

PROG = "python -m budget_app"
DEFAULT_DATA_DIR = "./data"
DATA_DIR_ENV = "BUDGET_APP_DATA_DIR"
DEFAULT_LIST_LIMIT = 20

logger = logging.getLogger("budget_app")


# ---------------------------------------------------------------------------
# 실행 컨텍스트
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Context:
    storage: Storage
    verbose: bool = False

    @property
    def transactions(self) -> TransactionService:
        return TransactionService(self.storage)

    @property
    def categories(self) -> CategoryService:
        return CategoryService(self.storage)


Handler = Callable[[argparse.Namespace, Context], int | None]


# ---------------------------------------------------------------------------
# argparse 설정
# ---------------------------------------------------------------------------


class UsageError(AppError):
    exit_code = 2


class Parser(argparse.ArgumentParser):
    """argparse 오류를 [오류]/[힌트] 형식으로 바꾸는 파서."""

    def error(self, message: str) -> NoReturn:
        translated = (
            message.replace("the following arguments are required", "필수 옵션이 없습니다")
            .replace("unrecognized arguments", "알 수 없는 인자")
            .replace("invalid choice", "잘못된 선택")
            .replace("expected one argument", "값이 필요합니다")
            .replace("argument ", "옵션 ")
            .replace("choose from", "선택 가능")
        )
        raise UsageError(translated, f"사용법: {self.prog} -help")


def flag(name: str) -> tuple[str, str]:
    """'-name'과 '--name' 표기를 모두 등록한다 (도움말에는 '-name'이 먼저 보인다)."""
    return (f"-{name}", f"--{name}")


def add_help(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-h", "-help", "--help", action="help", help="이 도움말을 출력합니다")


def common_options(suppress: bool) -> argparse.ArgumentParser:
    """모든 명령에서 쓸 수 있는 공통 옵션 (명령 앞/뒤 어디에 써도 동작)."""
    default = argparse.SUPPRESS if suppress else None
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        *flag("data-dir"),
        dest="data_dir",
        metavar="DIR",
        default=default,
        help=f"저장 폴더 (기본: {DEFAULT_DATA_DIR}, 환경변수 {DATA_DIR_ENV})",
    )
    parent.add_argument(
        *flag("verbose"),
        dest="verbose",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="실행 로그와 소요 시간을 화면에도 출력합니다",
    )
    return parent


class Commands:
    """하위 명령 등록 도우미."""

    def __init__(self, subparsers: argparse._SubParsersAction, parent: argparse.ArgumentParser) -> None:  # type: ignore[type-arg]
        self.subparsers = subparsers
        self.parent = parent

    def add(self, name: str, handler: Handler | None, help_text: str, description: str | None = None) -> argparse.ArgumentParser:
        parser = self.subparsers.add_parser(
            name,
            allow_abbrev=False,
            help=help_text,
            description=description or help_text,
            add_help=False,
            parents=[self.parent],
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        add_help(parser)
        if handler is not None:
            parser.set_defaults(handler=handler)
        return parser

    def group(
        self, name: str, help_text: str, description: str | None = None, default: Handler | None = None
    ) -> Commands:
        """budget set / category add 처럼 2단계 명령을 만든다. default는 하위 명령 생략 시 실행할 핸들러."""
        parser = self.add(name, None, help_text, description)
        parser.set_defaults(handler=default or _missing_subcommand(parser))
        sub = parser.add_subparsers(dest=f"{name}_command", metavar="<subcommand>", parser_class=Parser)
        return Commands(sub, self.parent)


def _missing_subcommand(parser: argparse.ArgumentParser) -> Handler:
    def handler(_: argparse.Namespace, __: Context) -> int:
        raise UsageError("하위 명령을 지정하세요.", f"사용법: {parser.prog} -help")

    return handler


def option_type(parse: Callable[[str], object]) -> Callable[[str], object]:
    """models의 검증 함수를 argparse type으로 쓴다. ValidationError는 그대로 전달된다."""
    return parse


def build_parser() -> Parser:
    parser = Parser(
        prog=PROG,
        allow_abbrev=False,
        description="콘솔 가계부 - 수입/지출 기록, 검색, 월별 요약, 예산, CSV 입출력",
        epilog="명령별 사용법: python -m budget_app <command> -help",
        add_help=False,
        parents=[common_options(suppress=False)],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_help(parser)
    parser.add_argument(*flag("version"), action="version", version=f"budget_app {__version__}", help="버전을 출력합니다")
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=Parser)
    commands = Commands(sub, common_options(suppress=True))

    register_transaction_commands(commands)
    register_report_commands(commands)
    register_category_commands(commands)
    register_io_commands(commands)
    register_bonus_commands(commands)
    return parser


# ---------------------------------------------------------------------------
# 거래: add / list / search / update / delete
# ---------------------------------------------------------------------------


def register_transaction_commands(commands: Commands) -> None:
    commands.add(
        "add",
        cmd_add,
        "거래 추가 (대화형 입력)",
        "날짜/타입/카테고리/금액/메모/태그를 차례로 입력받아 거래를 저장합니다.\n잘못 입력하면 이유를 보여주고 다시 묻습니다.",
    )

    p = commands.add("list", cmd_list, "거래 목록 (최신순)")
    p.add_argument(
        *flag("limit"),
        type=_non_negative_int,
        default=DEFAULT_LIST_LIMIT,
        metavar="N",
        help=f"출력할 최대 건수 (기본 {DEFAULT_LIST_LIMIT}, 0이면 전체)",
    )

    p = commands.add(
        "search",
        cmd_search,
        "조건 검색 (최신순)",
        "조건은 모두 AND로 결합됩니다. 예:\n  search -from 2024-01-01 -to 2024-01-31 -category food -q 점심",
    )
    add_filter_options(p)
    p.add_argument(*flag("limit"), type=_non_negative_int, default=0, metavar="N", help="최대 건수 (기본 0=전체)")

    p = commands.add(
        "update",
        cmd_update,
        "거래 수정 (옵션 방식)",
        "지정한 옵션의 필드만 수정합니다. 예:\n  update -id TX-000012 -amount 18000 -memo 저녁\n"
        "메모/태그를 지우려면 빈 값을 주세요: -memo \"\" -tags \"\"",
    )
    p.add_argument(*flag("id"), dest="id", required=True, type=option_type(parse_tx_id), help="수정할 거래 id (예: TX-000012)")
    p.add_argument(*flag("date"), type=option_type(parse_date), metavar="YYYY-MM-DD", help="날짜")
    p.add_argument(*flag("type"), type=option_type(TransactionType.parse), metavar="income|expense", help="타입")
    p.add_argument(*flag("category"), metavar="NAME", help="카테고리 (등록된 것만)")
    p.add_argument(*flag("amount"), type=option_type(parse_amount), metavar="N", help="금액 (양의 정수)")
    p.add_argument(*flag("memo"), metavar="TEXT", help="메모 (빈 값이면 삭제)")
    p.add_argument(*flag("tags"), metavar="a,b", help="태그, 쉼표 구분 (빈 값이면 삭제)")

    p = commands.add("delete", cmd_delete, "거래 삭제", "예: delete -id TX-000012")
    p.add_argument(*flag("id"), dest="id", required=True, type=option_type(parse_tx_id), help="삭제할 거래 id")


def add_filter_options(p: argparse.ArgumentParser) -> None:
    p.add_argument(*flag("from"), dest="date_from", type=option_type(parse_date), metavar="YYYY-MM-DD", help="시작일(포함)")
    p.add_argument(*flag("to"), dest="date_to", type=option_type(parse_date), metavar="YYYY-MM-DD", help="종료일(포함)")
    p.add_argument(*flag("category"), metavar="NAME", help="카테고리")
    p.add_argument(*flag("type"), type=option_type(TransactionType.parse), metavar="income|expense", help="타입")
    p.add_argument(*flag("q"), dest="keyword", metavar="TEXT", help="메모 키워드 (대소문자 무시, 부분 일치)")
    p.add_argument(*flag("tag"), metavar="TAG", help="태그 (정확히 일치)")


def filter_from_args(args: argparse.Namespace) -> TransactionFilter:
    category = getattr(args, "category", None)
    keyword = getattr(args, "keyword", None)
    tag = getattr(args, "tag", None)
    return TransactionFilter(
        date_from=getattr(args, "date_from", None),
        date_to=getattr(args, "date_to", None),
        category=normalize_category(category) if category else None,
        type=getattr(args, "type", None),
        keyword=keyword.strip() if keyword and keyword.strip() else None,
        tag=parse_tags(tag)[0] if tag and parse_tags(tag) else None,
    )


def _parse_int(raw: str, hint: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise ValidationError(f"정수를 입력하세요: '{raw}'", hint) from None


def _non_negative_int(raw: str) -> int:
    """-limit: 0 이상 (0이면 전체)."""
    value = _parse_int(raw, "예: -limit 10")
    if value < 0:
        raise ValidationError(f"0 이상의 정수를 입력하세요: {value}", "예: -limit 10 (0이면 전체)")
    return value


def _positive_int(raw: str) -> int:
    """-top: 1 이상."""
    value = _parse_int(raw, "예: -top 3")
    if value < 1:
        raise ValidationError(f"1 이상의 정수를 입력하세요: {value}", "예: -top 3")
    return value


@log_execution
@timed
def cmd_add(args: argparse.Namespace, ctx: Context) -> None:
    categories = ctx.categories
    print("거래를 추가합니다. (Ctrl+C로 취소)")
    tx_date = ask_required("날짜(YYYY-MM-DD): ", parse_date)
    tx_type = ask_required("타입(income/expense): ", TransactionType.parse)
    category = ask_category(categories.store.exists, categories.list, categories.add)
    amount = ask_required("금액(양수): ", parse_amount)
    memo = ask("메모(선택): ", normalize_memo, optional=True, default="") or ""
    tags = ask("태그(쉼표로 구분, 없으면 엔터): ", parse_tags, optional=True, default=()) or ()
    tx = ctx.transactions.add(TransactionDraft(tx_type, tx_date, amount, category, memo, tags))
    print(f"[저장 완료] id={tx.id}")


def print_transactions(transactions: Sequence[object], total: int, empty_hint: str) -> None:
    if not transactions:
        print("조회된 거래가 없습니다.")
        print(f"[힌트] {empty_hint}")
        return
    for line in fmt.transaction_table(transactions):  # type: ignore[arg-type]
        print(line)
    shown = len(transactions)
    suffix = f" (전체 {total}건 중 최신 {shown}건)" if total > shown else f" ({shown}건)"
    print(f"-- 최신순{suffix}")


@log_execution
@timed
def cmd_list(args: argparse.Namespace, ctx: Context) -> None:
    limit = args.limit or None
    rows, total = ctx.transactions.latest_with_total(TransactionFilter(), limit)
    print_transactions(rows, total, "'add' 명령으로 거래를 추가하거나 'import -from <csv>'로 가져오세요.")


@log_execution
@timed
def cmd_search(args: argparse.Namespace, ctx: Context) -> None:
    flt = filter_from_args(args)
    rows, total = ctx.transactions.latest_with_total(flt, args.limit or None)
    print_transactions(rows, total, "조건을 줄이거나 날짜 범위(-from/-to)를 넓혀 보세요.")


@log_execution
@timed
def cmd_update(args: argparse.Namespace, ctx: Context) -> None:
    changes = TransactionChanges(
        date=args.date,
        type=args.type,
        category=args.category,
        amount=args.amount,
        memo=normalize_memo(args.memo) if args.memo is not None else None,
        tags=parse_tags(args.tags) if args.tags is not None else None,
    )
    before, after = ctx.transactions.update(args.id, changes)
    if before == after:
        print(f"[변경 없음] id={after.id} (입력값이 기존 값과 같습니다)")
        return
    print(f"[수정 완료] id={after.id}")
    for name in ("date", "type", "category", "amount", "memo", "tags"):
        old, new = getattr(before, name), getattr(after, name)
        if old != new:
            print(f"  {name}: {_show(old)} -> {_show(new)}")


def _show(value: object) -> str:
    if isinstance(value, tuple):
        return ",".join(value) or "(없음)"
    if isinstance(value, TransactionType):
        return value.value
    if value == "":
        return "(없음)"
    return str(value)


@log_execution
@timed
def cmd_delete(args: argparse.Namespace, ctx: Context) -> None:
    tx = ctx.transactions.delete(args.id)
    print(f"[삭제 완료] id={tx.id} ({fmt.describe(tx)})")


# ---------------------------------------------------------------------------
# summary / budget
# ---------------------------------------------------------------------------


def _current_month() -> str:
    return date.today().strftime("%Y-%m")


def register_report_commands(commands: Commands) -> None:
    p = commands.add(
        "summary",
        cmd_summary,
        "월별 요약 (총수입/총지출/잔액/지출 TOP N/예산)",
        "예: summary -month 2024-01 -top 3\n예산이 설정된 달은 사용률과 초과 경고를 함께 출력합니다.",
    )
    p.add_argument(
        *flag("month"), type=option_type(parse_month), metavar="YYYY-MM", help="대상 월 (기본: 이번 달)"
    )
    p.add_argument(*flag("top"), type=_positive_int, default=5, metavar="N", help="지출 TOP N 카테고리 수 (기본 5)")

    budget = commands.group("budget", "월 예산 설정/조회", "예: budget set -month 2024-01 -amount 500000")
    p = budget.add("set", cmd_budget_set, "월 예산 설정 (이미 있으면 덮어씀)")
    p.add_argument(*flag("month"), required=True, type=option_type(parse_month), metavar="YYYY-MM", help="대상 월")
    p.add_argument(*flag("amount"), required=True, type=option_type(parse_amount), metavar="N", help="예산 금액 (양의 정수)")
    p = budget.add("get", cmd_budget_get, "월 예산과 현재 사용률 조회")
    p.add_argument(*flag("month"), type=option_type(parse_month), metavar="YYYY-MM", help="대상 월 (기본: 이번 달)")
    budget.add("list", cmd_budget_list, "설정된 예산 전체 조회")
    p = budget.add("remove", cmd_budget_remove, "월 예산 삭제")
    p.add_argument(*flag("month"), required=True, type=option_type(parse_month), metavar="YYYY-MM", help="대상 월")


@log_execution
@timed
def cmd_summary(args: argparse.Namespace, ctx: Context) -> None:
    month = args.month or _current_month()
    summary = ReportService(ctx.storage).monthly_summary(month, args.top)
    print(f"== {month} 월별 요약 ==")
    if not summary.has_data:
        print("데이터 없음 (해당 월의 거래가 없습니다)")
    else:
        print(f"총 수입: {fmt.money(summary.income)}")
        print(f"총 지출: {fmt.money(summary.expense)}")
        print(f"잔액: {fmt.money(summary.balance)}")
        print(f"거래 건수: {summary.count}건")
    _print_budget_status(summary.budget, month)
    if summary.has_data:
        print()
        print(f"지출 TOP {args.top}")
        if not summary.top_expenses:
            print("  (지출 내역 없음)")
        for rank, (category, amount) in enumerate(summary.top_expenses, start=1):
            share = amount / summary.expense * 100 if summary.expense else 0
            print(f"{rank}) {category} {fmt.money(amount)} ({share:.1f}%)")


def _print_budget_status(status: BudgetStatus | None, month: str) -> None:
    if status is None:
        print(f"예산: 미설정 (설정: budget set -month {month} -amount <금액>)")
        return
    print(f"예산: {fmt.money(status.budget)} (사용률 {status.usage_pct:.1f}%) {fmt.usage_bar(status.usage_pct)}")
    if status.is_over:
        print(f"[경고] 예산을 {fmt.money(-status.remaining)} 초과했습니다!")
    elif status.is_warning:
        print(f"[주의] 예산의 {status.usage_pct:.1f}%를 사용했습니다. 남은 예산: {fmt.money(status.remaining)}")
    else:
        print(f"남은 예산: {fmt.money(status.remaining)}")


@log_execution
@timed
def cmd_budget_set(args: argparse.Namespace, ctx: Context) -> None:
    budget, replaced = BudgetService(ctx.storage).set(args.month, args.amount)
    note = " (기존 예산을 변경함)" if replaced else ""
    print(f"[저장 완료] {budget.month} 예산 {fmt.money(budget.amount)}{note}")


@log_execution
@timed
def cmd_budget_get(args: argparse.Namespace, ctx: Context) -> None:
    month = args.month or _current_month()
    budget = BudgetService(ctx.storage).get(month)
    spent = ReportService(ctx.storage).monthly_summary(month, 0).expense
    print(f"== {month} 예산 ==")
    _print_budget_status(BudgetStatus(budget.amount, spent), month)
    print(f"지출: {fmt.money(spent)}")


@log_execution
@timed
def cmd_budget_list(args: argparse.Namespace, ctx: Context) -> None:
    budgets = BudgetService(ctx.storage).list()
    if not budgets:
        print("설정된 예산이 없습니다.")
        print("[힌트] budget set -month YYYY-MM -amount <금액> 으로 설정하세요.")
        return
    rows = [(b.month, f"{b.amount:,}") for b in budgets]
    for line in fmt.render_table(("월", "예산(원)"), rows, ("left", "right")):
        print(line)


@log_execution
@timed
def cmd_budget_remove(args: argparse.Namespace, ctx: Context) -> None:
    BudgetService(ctx.storage).remove(args.month)
    print(f"[삭제 완료] {args.month} 예산")


# ---------------------------------------------------------------------------
# category
# ---------------------------------------------------------------------------


def register_category_commands(commands: Commands) -> None:
    category = commands.group(
        "category",
        "카테고리 관리 (add/list/remove)",
        "카테고리 파일이 비어 있으면 기본 카테고리(food, transport, rent, salary, shopping,\n"
        "utilities, health, etc)를 자동 생성합니다.",
    )
    p = category.add("add", cmd_category_add, "카테고리 추가 (-name 생략 시 대화형 입력)")
    p.add_argument(*flag("name"), metavar="NAME", help="카테고리명")
    category.add("list", cmd_category_list, "카테고리 목록 (사용 건수 포함)")
    p = category.add(
        "remove",
        cmd_category_remove,
        "카테고리 삭제",
        "사용 중인 카테고리는 삭제가 막힙니다. -replace로 대체 카테고리를 지정하면\n"
        "해당 거래/반복 내역을 대체 카테고리로 옮긴 뒤 삭제합니다.\n"
        "예: category remove -name cafe -replace food",
    )
    p.add_argument(*flag("name"), metavar="NAME", help="삭제할 카테고리명 (생략 시 대화형 입력)")
    p.add_argument(*flag("replace"), metavar="NAME", help="사용 중인 내역을 옮길 대체 카테고리")


@log_execution
@timed
def cmd_category_add(args: argparse.Namespace, ctx: Context) -> None:
    raw = args.name if args.name is not None else ask_required("카테고리명: ", normalize_category)
    name = ctx.categories.add(raw)
    print(f"[저장 완료] category={name}")


@log_execution
@timed
def cmd_category_list(args: argparse.Namespace, ctx: Context) -> None:
    names = ctx.categories.list()
    if not names:
        print("등록된 카테고리가 없습니다.")
        print("[힌트] 'category add'로 카테고리를 추가하세요.")
        return
    usage: dict[str, int] = {}
    for tx in ctx.storage.transactions.stream():  # 한 번만 스트리밍하며 사용 건수 집계
        usage[tx.category] = usage.get(tx.category, 0) + 1
    width = max(fmt.display_width(n) for n in names)
    for name in names:
        print(f"- {fmt.pad(name, width)}  (거래 {usage.get(name, 0)}건)")


@log_execution
@timed
def cmd_category_remove(args: argparse.Namespace, ctx: Context) -> None:
    raw = args.name if args.name is not None else ask_required("삭제할 카테고리명: ", normalize_category)
    result = ctx.categories.remove(raw, args.replace)
    if result.replaced_with:
        print(
            f"[이동 완료] 거래 {result.moved_transactions}건, 반복 내역 {result.moved_rules}건: "
            f"{result.name} -> {result.replaced_with}"
        )
    print(f"[삭제 완료] category={result.name}")


# ---------------------------------------------------------------------------
# import / export
# ---------------------------------------------------------------------------

CSV_SCHEMA_HELP = (
    "CSV 스키마 (UTF-8, 헤더 포함):\n"
    "  date(필수, YYYY-MM-DD), type(필수, income/expense), category(필수, 등록된 카테고리),\n"
    "  amount(필수, 양의 정수), memo(선택), tags(선택, 쉼표 구분 문자열)"
)
MAX_SKIP_DETAILS = 20


def register_io_commands(commands: Commands) -> None:
    p = commands.add(
        "import",
        cmd_import,
        "CSV에서 거래 일괄 가져오기",
        "예: import -from ./import.csv\n잘못된 행은 줄 번호와 사유를 보여주고 건너뜁니다.\n"
        "유효한 행은 모두 검증한 뒤 한 번에 저장합니다.\n\n" + CSV_SCHEMA_HELP,
    )
    p.add_argument(*flag("from"), dest="source", required=True, metavar="CSV", help="가져올 CSV 파일")
    p.add_argument(
        *flag("create-categories"),
        dest="create_categories",
        action="store_true",
        help="등록되지 않은 카테고리를 자동 등록 (기본: 해당 행 건너뜀)",
    )
    p.add_argument(
        *flag("skip-duplicates"),
        dest="skip_duplicates",
        action="store_true",
        help="기존 거래와 날짜/타입/카테고리/금액/메모/태그가 모두 같은 행은 건너뜀",
    )

    p = commands.add(
        "export",
        cmd_export,
        "조건에 맞는 거래를 CSV로 내보내기",
        "기간 조건(-month 또는 -from/-to) 중 하나 이상이 필수입니다. 예:\n"
        "  export -out export.csv -month 2024-01\n"
        "  export -out q1.csv -from 2024-01-01 -to 2024-03-31 -type expense\n\n" + CSV_SCHEMA_HELP,
    )
    p.add_argument(*flag("out"), required=True, metavar="CSV", help="저장할 CSV 파일 경로")
    p.add_argument(*flag("month"), type=option_type(parse_month), metavar="YYYY-MM", help="대상 월")
    add_filter_options(p)
    p.add_argument(*flag("force"), action="store_true", help="출력 파일이 이미 있으면 덮어씀")


@log_execution
@timed
def cmd_import(args: argparse.Namespace, ctx: Context) -> None:
    result = ImportExportService(ctx.storage).import_csv(
        Path(args.source), create_categories=args.create_categories, skip_duplicates=args.skip_duplicates
    )
    for name in result.created_categories:
        print(f"[카테고리 등록] {name}")
    for line_no, reason in result.skipped[:MAX_SKIP_DETAILS]:
        print(f"[건너뜀] {line_no}행: {reason}")
    if len(result.skipped) > MAX_SKIP_DETAILS:
        print(f"[건너뜀] ... 외 {len(result.skipped) - MAX_SKIP_DETAILS}행")
    if result.imported:
        print(f"[추가된 id] {result.imported[0].id} ~ {result.imported[-1].id}")
    print(f"[완료] imported={len(result.imported)}, skipped={len(result.skipped)}")


@log_execution
@timed
def cmd_export(args: argparse.Namespace, ctx: Context) -> None:
    if args.month and (args.date_from or args.date_to):
        raise UsageError("-month 와 -from/-to 는 함께 쓸 수 없습니다.", "둘 중 하나만 지정하세요.")
    if not (args.month or args.date_from or args.date_to):
        raise UsageError(
            "내보낼 기간 조건이 없습니다.",
            "-month YYYY-MM 또는 -from YYYY-MM-DD -to YYYY-MM-DD 중 하나 이상을 지정하세요.",
        )
    flt = filter_from_args(args)
    if args.month:
        first = TransactionFilter.for_month(args.month)
        flt = replace(flt, date_from=first.date_from, date_to=first.date_to)
    out = Path(args.out)
    count = ImportExportService(ctx.storage).export_csv(out, flt, overwrite=args.force)
    print(f"[완료] {out} ({count} records)")
    if count == 0:
        print("[안내] 조건에 맞는 거래가 없어 헤더만 저장했습니다.")


# ---------------------------------------------------------------------------
# backup / recurring (보너스)
# ---------------------------------------------------------------------------


def register_bonus_commands(commands: Commands) -> None:
    backup = commands.group(
        "backup",
        "데이터 백업/복구 (하위 명령 생략 시 백업 생성)",
        "data 파일을 <data-dir>/backups/<YYYYMMDD-HHMMSS>/ 폴더에 복사합니다.\n"
        "restore는 백업 파일을 먼저 검증하고, 현재 상태를 자동 백업한 뒤 복구합니다.",
        default=cmd_backup_create,
    )
    backup.add("create", cmd_backup_create, "백업 생성")
    backup.add("list", cmd_backup_list, "백업 목록 (최신순)")
    p = backup.add("restore", cmd_backup_restore, "백업으로 복구", "예: backup restore -name 20240115-093000")
    p.add_argument(*flag("name"), required=True, metavar="BACKUP", help="복구할 백업 이름 (backup list 참고)")
    p.add_argument(*flag("yes"), action="store_true", help="확인 질문 없이 복구")

    recurring = commands.group(
        "recurring",
        "반복 내역 관리 (월급/월세 등)",
        "매월 같은 날 반복되는 거래를 규칙으로 등록하고, apply로 특정 월의 거래를 생성합니다.\n"
        "같은 월에 apply를 여러 번 실행해도 중복 생성되지 않습니다.\n"
        "day가 그 달의 말일보다 크면(예: 31일 규칙의 2월) 말일로 생성합니다.",
    )
    recurring.add("add", cmd_recurring_add, "반복 내역 규칙 추가 (대화형 입력)")
    recurring.add("list", cmd_recurring_list, "반복 내역 규칙 목록")
    p = recurring.add("remove", cmd_recurring_remove, "반복 내역 규칙 삭제 (이미 생성된 거래는 유지)")
    p.add_argument(*flag("id"), dest="id", required=True, type=option_type(parse_recurring_id), help="규칙 id (예: RC-0001)")
    p = recurring.add("apply", cmd_recurring_apply, "해당 월의 반복 거래 생성", "예: recurring apply -month 2024-02")
    p.add_argument(*flag("month"), type=option_type(parse_month), metavar="YYYY-MM", help="대상 월 (기본: 이번 달)")


def _size(num_bytes: int) -> str:
    return f"{num_bytes / 1024:.1f}KB" if num_bytes >= 1024 else f"{num_bytes}B"


@log_execution
@timed
def cmd_backup_create(args: argparse.Namespace, ctx: Context) -> None:
    info = BackupService(ctx.storage).create()
    print(f"[백업 완료] {info.path} (파일 {info.files}개, {_size(info.size)})")


@log_execution
@timed
def cmd_backup_list(args: argparse.Namespace, ctx: Context) -> None:
    backups = BackupService(ctx.storage).list()
    if not backups:
        print("백업이 없습니다.")
        print("[힌트] 'backup'으로 백업을 생성하세요.")
        return
    rows = [(b.name, str(b.files), _size(b.size)) for b in backups]
    for line in fmt.render_table(("이름", "파일", "크기"), rows, ("left", "right", "right")):
        print(line)


@log_execution
@timed
def cmd_backup_restore(args: argparse.Namespace, ctx: Context) -> None:
    if not args.yes and not confirm(f"현재 데이터를 백업 '{args.name}'의 내용으로 되돌릴까요? (현재 상태는 자동 백업됩니다)"):
        print("[취소] 복구하지 않았습니다.")
        return
    safety, restored = BackupService(ctx.storage).restore(args.name)
    print(f"[자동 백업] 복구 전 상태: {safety.name}")
    print(f"[복구 완료] {restored.name}")


@log_execution
@timed
def cmd_recurring_add(args: argparse.Namespace, ctx: Context) -> None:
    categories = ctx.categories
    print("반복 내역을 추가합니다. (Ctrl+C로 취소)")
    tx_type = ask_required("타입(income/expense): ", TransactionType.parse)
    day = ask_required("매월 생성일(1~31): ", parse_day)
    category = ask_category(categories.store.exists, categories.list, categories.add)
    amount = ask_required("금액(양수): ", parse_amount)
    memo = ask("메모(선택): ", normalize_memo, optional=True, default="") or ""
    tags = ask("태그(쉼표로 구분, 없으면 엔터): ", parse_tags, optional=True, default=()) or ()
    rule = RecurringService(ctx.storage).add(tx_type, day, amount, category, memo, tags)
    print(f"[저장 완료] id={rule.id} (매월 {rule.day}일 {rule.type.value} {rule.category} {fmt.money(rule.amount)})")
    print("[힌트] recurring apply -month YYYY-MM 으로 해당 월의 거래를 생성하세요.")


@log_execution
@timed
def cmd_recurring_list(args: argparse.Namespace, ctx: Context) -> None:
    rules = RecurringService(ctx.storage).list()
    if not rules:
        print("등록된 반복 내역이 없습니다.")
        print("[힌트] 'recurring add'로 추가하세요.")
        return
    rows = [
        (
            r.id,
            f"{r.day}일",
            r.type.value,
            r.category,
            f"{r.amount:,}",
            fmt.truncate(r.memo, fmt.MEMO_MAX_WIDTH),
            ", ".join(r.applied_months[-3:]) + (" …" if len(r.applied_months) > 3 else ""),
        )
        for r in rules
    ]
    headers = ("ID", "매월", "타입", "카테고리", "금액", "메모", "적용된 월(최근)")
    for line in fmt.render_table(headers, rows, ("left", "right", "left", "left", "right", "left", "left")):
        print(line)


@log_execution
@timed
def cmd_recurring_remove(args: argparse.Namespace, ctx: Context) -> None:
    RecurringService(ctx.storage).remove(args.id)
    print(f"[삭제 완료] id={args.id} (이미 생성된 거래는 유지됩니다)")


@log_execution
@timed
def cmd_recurring_apply(args: argparse.Namespace, ctx: Context) -> None:
    month = args.month or _current_month()
    result = RecurringService(ctx.storage).apply(month)
    for tx in result.created:
        print(f"[생성] {tx.id} {fmt.describe(tx)}")
    for rule in result.skipped:
        print(f"[건너뜀] {rule.id}: {month}에 이미 생성됨")
    if not result.created and not result.skipped:
        print("등록된 반복 내역이 없습니다.")
        print("[힌트] 'recurring add'로 추가하세요.")
        return
    print(f"[완료] {month} created={len(result.created)}, skipped={len(result.skipped)}")


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


def configure_logging(log_file: Path | None, verbose: bool) -> None:
    root = logging.getLogger("budget_app")
    root.setLevel(logging.DEBUG)
    root.propagate = False
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    if log_file is not None:
        try:
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
        except OSError:
            pass  # 로그를 못 남겨도 본 기능은 동작해야 한다
        else:
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            root.addHandler(file_handler)
    if verbose:
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(logging.DEBUG)
        console.setFormatter(logging.Formatter("[로그] %(message)s"))
        root.addHandler(console)
    if not root.handlers:
        root.addHandler(logging.NullHandler())


def resolve_data_dir(raw: str | None) -> Path:
    value = raw or os.environ.get(DATA_DIR_ENV) or DEFAULT_DATA_DIR
    if not value.strip():
        raise ValidationError("데이터 폴더 경로가 비어 있습니다.", "예: -data-dir ./data")
    return Path(value).expanduser()


@handle_errors
def run(argv: Sequence[str] | None = None) -> int | None:
    parser = build_parser()
    args, extras = parser.parse_known_args(argv)
    if extras:  # 알 수 없는 인자는 실행한 명령의 도움말로 안내
        command = " ".join(
            str(getattr(args, key)) for key in ("command", f"{getattr(args, 'command', '')}_command") if getattr(args, key, None)
        )
        raise UsageError(
            f"알 수 없는 인자: {' '.join(extras)}", f"사용법: {PROG} {command} -help".replace("  ", " ")
        )
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    storage = Storage(resolve_data_dir(args.data_dir))
    notices = storage.initialize()
    configure_logging(storage.paths.log_file, args.verbose)
    logger.info("command: %s", " ".join(sys.argv[1:] if argv is None else argv))
    for notice in notices:
        print(f"[안내] {notice}", file=sys.stderr)
    handler: Handler = args.handler
    return handler(args, Context(storage, args.verbose))


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
    try:
        return run(argv)
    finally:
        logging.shutdown()
