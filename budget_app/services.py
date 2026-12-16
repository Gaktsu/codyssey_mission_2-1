"""서비스 계층: 비즈니스 규칙.

CLI는 입력을 받아 서비스에 넘기고 결과를 출력만 한다.
서비스는 저장소를 조합해 규칙(카테고리 존재 여부, 사용 중 카테고리 삭제 방지,
예산 사용률 계산 등)을 적용한다. 출력(print)은 하지 않는다.
"""

from __future__ import annotations

import csv
import heapq
import os
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path

from .errors import ConflictError, NotFoundError, StorageError, ValidationError
from .models import (
    Budget,
    Category,
    RecurringRule,
    Transaction,
    TransactionDraft,
    TransactionType,
    month_range,
    normalize_category,
    normalize_memo,
    parse_amount,
    parse_date,
    parse_tags,
)
from .storage import JsonlFile, JsonlTable, Storage

CSV_COLUMNS: tuple[str, ...] = ("date", "type", "category", "amount", "memo", "tags")
CSV_REQUIRED: tuple[str, ...] = ("date", "type", "category", "amount")
CSV_ENCODING = "utf-8"


# ---------------------------------------------------------------------------
# 검색 조건
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TransactionFilter:
    """검색/내보내기 조건. 모든 조건은 AND로 결합된다. None이면 해당 조건 없음."""

    date_from: date | None = None
    date_to: date | None = None
    category: str | None = None
    type: TransactionType | None = None
    keyword: str | None = None
    tag: str | None = None

    def __post_init__(self) -> None:
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValidationError(
                f"시작일({self.date_from})이 종료일({self.date_to})보다 늦습니다.",
                "-from 은 -to 보다 같거나 이른 날짜여야 합니다.",
            )

    @classmethod
    def for_month(cls, month: str, **kwargs: object) -> TransactionFilter:
        first, last = month_range(month)
        return cls(date_from=first, date_to=last, **kwargs)  # type: ignore[arg-type]

    def matches(self, tx: Transaction) -> bool:
        if self.date_from and tx.date < self.date_from:
            return False
        if self.date_to and tx.date > self.date_to:
            return False
        if self.category and tx.category != self.category:
            return False
        if self.type and tx.type is not self.type:
            return False
        if self.keyword and self.keyword.casefold() not in tx.memo.casefold():
            return False
        if self.tag and self.tag not in tx.tags:
            return False
        return True


@dataclass(frozen=True, slots=True)
class TransactionChanges:
    """update에서 바꿀 필드. None인 필드는 유지한다."""

    date: date | None = None
    type: TransactionType | None = None
    category: str | None = None
    amount: int | None = None
    memo: str | None = None
    tags: tuple[str, ...] | None = None

    def is_empty(self) -> bool:
        return all(getattr(self, f) is None for f in ("date", "type", "category", "amount", "memo", "tags"))


# ---------------------------------------------------------------------------
# 거래
# ---------------------------------------------------------------------------


class TransactionService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.repo = storage.transactions

    def require_category(self, name: str) -> str:
        category = normalize_category(name)
        if not self.storage.categories.exists(category):
            available = ", ".join(self.storage.categories.names()) or "(없음)"
            raise ValidationError(
                f"등록되지 않은 카테고리입니다: '{category}'",
                f"등록된 카테고리: {available} / 새 카테고리는 'category add'로 등록하세요.",
            )
        return category

    def add(self, draft: TransactionDraft) -> Transaction:
        self.require_category(draft.category)
        return self.repo.add(draft)

    def get(self, tx_id: str) -> Transaction:
        tx = self.repo.get(tx_id)
        if tx is None:
            raise NotFoundError(f"없는 데이터입니다: id={tx_id}", "'list' 또는 'search'로 존재하는 id를 확인하세요.")
        return tx

    def filtered(self, flt: TransactionFilter) -> Iterator[Transaction]:
        """조건에 맞는 거래를 파일에서 한 건씩 흘려보내는 제너레이터."""
        return (tx for tx in self.repo.stream() if flt.matches(tx))

    def latest(self, flt: TransactionFilter | None = None, limit: int | None = None) -> list[Transaction]:
        """조건에 맞는 거래를 최신순으로 돌려준다.

        limit이 있으면 heapq.nlargest로 상위 limit건만 메모리에 유지한다.
        → 파일이 아무리 커도 메모리 사용량은 O(limit).
        limit이 없으면 '조건에 맞는 건'만 모아 정렬한다(파일 전체가 아님).
        """
        return self.latest_with_total(flt, limit)[0]

    def latest_with_total(
        self, flt: TransactionFilter | None = None, limit: int | None = None
    ) -> tuple[list[Transaction], int]:
        """latest()와 같고, 조건에 맞는 전체 건수도 함께 돌려준다 (스트림을 한 번만 읽음)."""
        total = 0

        def counted() -> Iterator[Transaction]:
            nonlocal total
            for tx in self.filtered(flt or TransactionFilter()):
                total += 1
                yield tx

        if limit is not None:
            rows = heapq.nlargest(limit, counted(), key=lambda tx: tx.sort_key)
        else:
            rows = sorted(counted(), key=lambda tx: tx.sort_key, reverse=True)
        return rows, total

    def update(self, tx_id: str, changes: TransactionChanges) -> tuple[Transaction, Transaction]:
        if changes.is_empty():
            raise ValidationError(
                "수정할 항목이 없습니다.",
                "-date, -type, -category, -amount, -memo, -tags 중 하나 이상을 지정하세요.",
            )
        before = self.get(tx_id)
        category = self.require_category(changes.category) if changes.category is not None else before.category
        after = replace(
            before,
            date=changes.date or before.date,
            type=changes.type or before.type,
            category=category,
            amount=changes.amount if changes.amount is not None else before.amount,
            memo=changes.memo if changes.memo is not None else before.memo,
            tags=changes.tags if changes.tags is not None else before.tags,
        )
        if after == before:
            return before, after
        if not self.repo.update(after):  # 조회와 수정 사이에 삭제된 경우
            raise NotFoundError(f"없는 데이터입니다: id={tx_id}", "'list'로 존재하는 id를 확인하세요.")
        return before, after

    def delete(self, tx_id: str) -> Transaction:
        tx = self.repo.delete(tx_id)  # 한 번의 스트리밍으로 찾기와 삭제를 함께 처리
        if tx is None:
            raise NotFoundError(f"없는 데이터입니다: id={tx_id}", "'list' 또는 'search'로 존재하는 id를 확인하세요.")
        return tx


# ---------------------------------------------------------------------------
# 카테고리
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CategoryRemoval:
    name: str
    replaced_with: str | None
    moved_transactions: int
    moved_rules: int


class CategoryService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.store = storage.categories

    def list(self) -> list[str]:
        return self.store.names()

    def usage(self, name: str) -> int:
        return self.storage.transactions.count_by_category(name)

    def add(self, raw: str) -> str:
        name = normalize_category(raw)
        if self.store.exists(name):
            raise ConflictError(f"이미 등록된 카테고리입니다: '{name}'", "'category list'로 목록을 확인하세요.")
        self.store.add(name)
        return name

    def remove(self, raw: str, replace_with: str | None = None) -> CategoryRemoval:
        """카테고리를 삭제한다.

        사용 중인 내역(거래/반복 규칙)이 있으면 replace_with가 없으면 삭제를 막고,
        있으면 해당 내역의 카테고리를 replace_with로 바꾼 뒤 삭제한다.
        """
        name = normalize_category(raw)
        if not self.store.exists(name):
            raise NotFoundError(f"없는 카테고리입니다: '{name}'", "'category list'로 목록을 확인하세요.")
        tx_count = self.storage.transactions.count_by_category(name)
        rule_count = self.storage.recurring.count_by_category(name)
        target: str | None = None
        if tx_count or rule_count:
            if replace_with is None:
                raise ConflictError(
                    f"'{name}' 카테고리를 사용하는 내역이 있어 삭제할 수 없습니다 (거래 {tx_count}건, 반복 규칙 {rule_count}건).",
                    f"-replace <카테고리>로 대체 카테고리를 지정하세요. 예: category remove -name {name} -replace etc",
                )
            target = normalize_category(replace_with)
            if target == name:
                raise ValidationError("대체 카테고리가 삭제할 카테고리와 같습니다.", "다른 카테고리를 지정하세요.")
            if not self.store.exists(target):
                raise NotFoundError(
                    f"대체 카테고리가 등록되어 있지 않습니다: '{target}'", "'category add'로 먼저 등록하거나 'category list'로 확인하세요."
                )
            # 내역을 먼저 옮기고 카테고리를 지운다: 중간에 실패해도 '없는 카테고리를 가리키는 거래'가 생기지 않는다.
            self.storage.transactions.reassign_category(name, target)
            self.storage.recurring.reassign_category(name, target)
        self.store.remove(name)
        return CategoryRemoval(name, target, tx_count, rule_count)


# ---------------------------------------------------------------------------
# 예산 / 요약
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    budget: int
    spent: int

    @property
    def usage_pct(self) -> float:
        return self.spent / self.budget * 100

    @property
    def remaining(self) -> int:
        return self.budget - self.spent

    @property
    def is_over(self) -> bool:
        return self.spent > self.budget

    @property
    def is_warning(self) -> bool:
        """사용률 80% 이상이면 주의."""
        return not self.is_over and self.usage_pct >= 80


@dataclass(frozen=True, slots=True)
class MonthlySummary:
    month: str
    income: int
    expense: int
    count: int
    top_expenses: list[tuple[str, int]] = field(default_factory=list)
    budget: BudgetStatus | None = None

    @property
    def balance(self) -> int:
        return self.income - self.expense

    @property
    def has_data(self) -> bool:
        return self.count > 0


class BudgetService:
    def __init__(self, storage: Storage) -> None:
        self.store = storage.budgets

    def set(self, month: str, amount: int) -> tuple[Budget, bool]:
        budget = Budget(month, amount)
        replaced = self.store.set(budget)
        return budget, replaced

    def get(self, month: str) -> Budget:
        budget = self.store.get(month)
        if budget is None:
            raise NotFoundError(f"{month} 예산이 설정되어 있지 않습니다.", f"budget set -month {month} -amount <금액> 으로 설정하세요.")
        return budget

    def list(self) -> list[Budget]:
        return self.store.all()

    def remove(self, month: str) -> None:
        if not self.store.remove(month):
            raise NotFoundError(f"{month} 예산이 설정되어 있지 않습니다.", "'budget list'로 설정된 예산을 확인하세요.")


class ReportService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.transactions = TransactionService(storage)

    def monthly_summary(self, month: str, top: int) -> MonthlySummary:
        """해당 월 거래를 스트리밍으로 한 번만 훑으며 합계를 누적한다."""
        income = expense = count = 0
        by_category: dict[str, int] = defaultdict(int)
        for tx in self.transactions.filtered(TransactionFilter.for_month(month)):
            count += 1
            if tx.type is TransactionType.INCOME:
                income += tx.amount
            else:
                expense += tx.amount
                by_category[tx.category] += tx.amount
        top_expenses = sorted(by_category.items(), key=lambda kv: (-kv[1], kv[0]))[:top]  # 금액 내림차순, 동액이면 이름순
        budget = self.storage.budgets.get(month)
        status = BudgetStatus(budget.amount, expense) if budget else None
        return MonthlySummary(month, income, expense, count, top_expenses, status)


# ---------------------------------------------------------------------------
# CSV 가져오기 / 내보내기
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ImportResult:
    imported: list[Transaction] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)  # (CSV 줄 번호, 사유)
    created_categories: list[str] = field(default_factory=list)


class ImportExportService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.transactions = TransactionService(storage)

    # -- import -------------------------------------------------------------

    def import_csv(self, path: Path, create_categories: bool = False, skip_duplicates: bool = False) -> ImportResult:
        """CSV를 읽어 거래를 일괄 등록한다.

        - 잘못된 행은 줄 번호와 사유를 기록하고 건너뛴다(skipped).
        - 유효한 행은 모두 검증이 끝난 뒤 한 번에 저장한다:
          검증 도중 오류가 나도 일부만 저장되는 일이 없다.
        """
        if not path.exists():
            raise NotFoundError(f"가져올 파일이 없습니다: {path}", "경로를 확인하세요. 예: import -from ./import.csv")
        if path.is_dir():
            raise ValidationError(f"파일이 아니라 폴더입니다: {path}", "CSV 파일 경로를 지정하세요.")

        result = ImportResult()
        categories = set(self.storage.categories.names())
        new_categories: list[str] = []
        drafts: list[TransactionDraft] = []
        seen: set[tuple[object, ...]] = set()
        if skip_duplicates:
            seen = {_dup_key(tx) for tx in self.storage.transactions.stream()}

        try:
            with path.open("r", encoding="utf-8-sig", newline="") as fh:  # utf-8-sig: 엑셀 BOM 허용
                reader = csv.DictReader(fh)
                header = [h.strip().lower() for h in (reader.fieldnames or [])]
                duplicated = sorted({h for h in header if h and header.count(h) > 1})
                if duplicated:
                    raise ValidationError(
                        f"CSV 헤더에 같은 컬럼이 여러 번 있습니다: {', '.join(duplicated)}",
                        f"각 컬럼은 한 번만 적으세요: {','.join(CSV_COLUMNS)}",
                    )
                missing = [c for c in CSV_REQUIRED if c not in header]
                if missing:
                    raise ValidationError(
                        f"CSV 헤더에 필수 컬럼이 없습니다: {', '.join(missing)}",
                        f"첫 줄에 헤더가 있어야 합니다: {','.join(CSV_COLUMNS)}",
                    )
                reader.fieldnames = header
                for row in reader:
                    line_no = reader.line_num
                    if all(not (v or "").strip() for k, v in row.items() if k is not None):
                        continue  # 빈 줄
                    try:
                        draft = _draft_from_row(row)
                    except ValidationError as exc:
                        result.skipped.append((line_no, exc.message))
                        continue
                    if draft.category not in categories:
                        if not create_categories:
                            result.skipped.append(
                                (line_no, f"등록되지 않은 카테고리 '{draft.category}' (-create-categories로 자동 등록 가능)")
                            )
                            continue
                        categories.add(draft.category)
                        new_categories.append(draft.category)
                    if skip_duplicates:
                        key = _dup_key(draft)
                        if key in seen:
                            result.skipped.append((line_no, "이미 존재하는 거래와 동일(중복)"))
                            continue
                        seen.add(key)
                    drafts.append(draft)
        except UnicodeDecodeError:
            raise ValidationError(f"UTF-8로 읽을 수 없는 파일입니다: {path}", "CSV를 UTF-8 인코딩으로 저장한 뒤 다시 시도하세요.") from None
        except csv.Error as exc:
            raise ValidationError(f"CSV 형식 오류: {exc}", "따옴표/쉼표가 올바른지 확인하세요.") from None

        for name in new_categories:
            self.storage.categories.add(name)
        result.created_categories = new_categories
        result.imported = self.storage.transactions.add_many(drafts)
        return result

    # -- export -------------------------------------------------------------

    def export_csv(self, path: Path, flt: TransactionFilter, overwrite: bool = False) -> int:
        """조건에 맞는 거래를 날짜 오름차순으로 CSV에 저장한다. 임시 파일에 쓴 뒤 교체한다."""
        if path.exists() and path.is_dir():
            raise ValidationError(f"출력 경로가 폴더입니다: {path}", "파일 이름까지 지정하세요. 예: -out export.csv")
        if path.exists() and not overwrite:
            raise ConflictError(f"이미 존재하는 파일입니다: {path}", "덮어쓰려면 -force 옵션을 추가하거나 다른 파일명을 지정하세요.")
        rows = sorted(self.transactions.filtered(flt), key=lambda tx: tx.sort_key)
        parent = path.resolve().parent
        if not parent.exists():
            raise NotFoundError(f"출력 폴더가 없습니다: {parent}", "폴더를 먼저 만들거나 경로를 확인하세요.")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding=CSV_ENCODING, newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(CSV_COLUMNS)
                for tx in rows:
                    writer.writerow(
                        [tx.date.isoformat(), tx.type.value, tx.category, tx.amount, tx.memo, ",".join(tx.tags)]
                    )
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return len(rows)


def _draft_from_row(row: dict[str, str | None]) -> TransactionDraft:
    def cell(name: str) -> str:
        return (row.get(name) or "").strip()

    for name in CSV_REQUIRED:
        if not cell(name):
            raise ValidationError(f"필수 값 '{name}'이(가) 비어 있음")
    return TransactionDraft(
        type=TransactionType.parse(cell("type")),
        date=parse_date(cell("date")),
        amount=parse_amount(cell("amount")),
        category=normalize_category(cell("category")),
        memo=normalize_memo(cell("memo")),
        tags=parse_tags(cell("tags")),
    )


def _dup_key(tx: Transaction | TransactionDraft) -> tuple[object, ...]:
    return (tx.date, tx.type, tx.category, tx.amount, tx.memo, tx.tags)


# ---------------------------------------------------------------------------
# 백업 (보너스)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BackupInfo:
    name: str
    path: Path
    files: int
    size: int


class BackupService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.paths = storage.paths

    def create(self) -> BackupInfo:
        """data 파일들을 backups/<타임스탬프>/ 폴더에 복사한다."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.paths.backups / stamp
        suffix = 1
        while target.exists():  # 같은 초에 여러 번 실행한 경우
            suffix += 1
            target = self.paths.backups / f"{stamp}-{suffix}"
        target.mkdir(parents=True)
        for src in self.paths.data_files():
            if src.exists():
                shutil.copy2(src, target / src.name)
        return self._info(target)

    def list(self) -> list[BackupInfo]:
        if not self.paths.backups.exists():
            return []
        dirs = sorted((p for p in self.paths.backups.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
        return [self._info(d) for d in dirs]

    def restore(self, name: str) -> tuple[BackupInfo, BackupInfo]:
        """백업으로 되돌린다. 복구 전 현재 상태를 자동 백업하고, 백업 파일이 모두 정상인지 먼저 검증한다.

        (자동 백업, 복구한 백업) 정보를 돌려준다.
        """
        source = self.paths.backups / name
        if not name or Path(name).name != name or not source.is_dir():
            raise NotFoundError(f"백업을 찾을 수 없습니다: '{name}'", "'backup list'로 백업 이름을 확인하세요.")
        files = [source / p.name for p in self.paths.data_files() if (source / p.name).exists()]
        if not files:
            raise StorageError(f"백업 폴더에 데이터 파일이 없습니다: {source}", "다른 백업을 선택하세요.")
        self._validate_backup(source)
        safety = self.create()
        for src in files:
            dst = self.paths.root / src.name
            tmp = dst.with_name(f".{dst.name}.restore.tmp")
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        return safety, self._info(source)

    def _validate_backup(self, source: Path) -> None:
        checks = {
            self.paths.transactions.name: (Transaction.from_dict, Transaction.to_dict),
            self.paths.categories.name: (Category.from_dict, Category.to_dict),
            self.paths.budgets.name: (Budget.from_dict, Budget.to_dict),
            self.paths.recurring.name: (RecurringRule.from_dict, RecurringRule.to_dict),
        }
        for file_name, (decode, encode) in checks.items():
            path = source / file_name
            if path.exists():
                for _ in JsonlTable(path, decode, encode).stream():  # type: ignore[arg-type]
                    pass
        seq = source / self.paths.sequences.name
        if seq.exists():
            for _ in JsonlFile(seq).iter_records():
                pass

    @staticmethod
    def _info(path: Path) -> BackupInfo:
        files = [p for p in path.iterdir() if p.is_file()]
        return BackupInfo(path.name, path, len(files), sum(p.stat().st_size for p in files))


# ---------------------------------------------------------------------------
# 반복 내역 (보너스)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RecurringApplyResult:
    month: str
    created: list[Transaction]
    skipped: list[RecurringRule]  # 이미 해당 월에 생성된 규칙


class RecurringService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.store = storage.recurring
        self.transactions = TransactionService(storage)

    def add(
        self,
        type_: TransactionType,
        day: int,
        amount: int,
        category: str,
        memo: str = "",
        tags: tuple[str, ...] = (),
    ) -> RecurringRule:
        category = self.transactions.require_category(category)
        rule = RecurringRule(self.store.next_id(), type_, day, amount, category, memo, tags)
        self.store.add(rule)
        return rule

    def list(self) -> list[RecurringRule]:
        return self.store.all()

    def remove(self, rule_id: str) -> None:
        if not self.store.remove(rule_id):
            raise NotFoundError(f"없는 반복 내역입니다: id={rule_id}", "'recurring list'로 id를 확인하세요.")

    def apply(self, month: str) -> RecurringApplyResult:
        """해당 월에 아직 생성하지 않은 규칙의 거래를 만든다. 같은 월에 두 번 실행해도 중복 생성되지 않는다."""
        rules = self.store.all()
        pending = [r for r in rules if month not in r.applied_months]
        skipped = [r for r in rules if month in r.applied_months]
        for rule in pending:
            self.transactions.require_category(rule.category)
        created = self.storage.transactions.add_many([r.draft_for(month) for r in pending])
        for rule in pending:
            self.store.update(replace(rule, applied_months=tuple(sorted({*rule.applied_months, month}))))
        return RecurringApplyResult(month, created, skipped)
