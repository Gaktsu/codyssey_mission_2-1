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
from dataclasses import dataclass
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
    parse_month,
    parse_tags,
    parse_tx_id,
)
from .prompts import ask, ask_category, ask_required
from .services import (
    CategoryService,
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

    def group(self, name: str, help_text: str, description: str | None = None) -> Commands:
        """budget set / category add 처럼 2단계 명령을 만든다."""
        parser = self.add(name, None, help_text, description)
        parser.set_defaults(handler=_missing_subcommand(parser))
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


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ValidationError(f"정수를 입력하세요: '{raw}'", "예: -limit 10") from None
    if value < 0:
        raise ValidationError(f"0 이상의 정수를 입력하세요: {value}", "예: -limit 10 (0이면 전체)")
    return value


def _positive_int(raw: str) -> int:
    value = _non_negative_int(raw)
    if value == 0:
        raise ValidationError("1 이상의 정수를 입력하세요.", "예: -top 3")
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
    args = parser.parse_args(argv)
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
