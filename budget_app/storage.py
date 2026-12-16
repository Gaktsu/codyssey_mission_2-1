"""저장소 계층: JSONL 파일 입출력.

설계 원칙
- 읽기는 항상 제너레이터로 한 줄씩 스트리밍한다(파일 전체를 메모리에 올리지 않음).
- 추가(append)는 파일 끝에 덧붙이고 fsync로 디스크 반영을 보장한다.
- 수정/삭제는 '원본 스트리밍 → 임시 파일에 쓰기 → fsync → os.replace'로
  원자적으로 교체한다. 중간에 실패해도 원본은 그대로 남는다.
- 손상된 줄을 만나면 조용히 버리지 않고 줄 번호와 함께 오류를 낸다.
  (조용히 건너뛰면 다음 재작성 때 그 줄이 영구히 사라지기 때문)
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Generic, TypeVar

from .errors import AppError, StorageError
from .models import (
    Budget,
    Category,
    RecurringRule,
    Transaction,
    TransactionDraft,
    format_recurring_id,
    format_tx_id,
    recurring_id_seq,
    tx_id_seq,
)

FILE_EXT = ".jsonl"
ENCODING = "utf-8"
DEFAULT_CATEGORIES: tuple[str, ...] = (
    "food",
    "transport",
    "rent",
    "salary",
    "shopping",
    "utilities",
    "health",
    "etc",
)

Record = dict[str, Any]


# ---------------------------------------------------------------------------
# 경로
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DataPaths:
    """데이터 폴더 안의 파일 위치 모음."""

    root: Path

    @property
    def transactions(self) -> Path:
        return self.root / f"transactions{FILE_EXT}"

    @property
    def categories(self) -> Path:
        return self.root / f"categories{FILE_EXT}"

    @property
    def budgets(self) -> Path:
        return self.root / f"budgets{FILE_EXT}"

    @property
    def recurring(self) -> Path:
        return self.root / f"recurring{FILE_EXT}"

    @property
    def sequences(self) -> Path:
        return self.root / f"sequences{FILE_EXT}"

    @property
    def log_file(self) -> Path:
        return self.root / "app.log"

    @property
    def backups(self) -> Path:
        return self.root / "backups"

    def data_files(self) -> list[Path]:
        """백업 대상이 되는 데이터 파일 목록."""
        return [self.transactions, self.categories, self.budgets, self.recurring, self.sequences]


# ---------------------------------------------------------------------------
# 저수준 JSONL 파일
# ---------------------------------------------------------------------------


class JsonlFile:
    """JSON Lines 파일 하나에 대한 스트리밍 읽기/추가/원자적 재작성."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def ensure_exists(self) -> bool:
        """파일이 없으면 빈 파일을 만든다. 새로 만들었으면 True."""
        if self.path.exists():
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        return True

    def iter_records(self) -> Iterator[tuple[int, Record]]:
        """(줄 번호, 레코드)를 한 줄씩 yield 한다. 빈 줄은 건너뛴다."""
        if not self.path.exists():
            return
        line_no = 0
        # utf-8-sig: 메모장 등이 붙인 BOM은 무시하고 읽는다 (쓰기는 BOM 없는 UTF-8)
        with self.path.open("r", encoding="utf-8-sig", newline="") as fh:
            lines = iter(fh)
            while True:
                try:
                    line = next(lines)
                except StopIteration:
                    return
                except UnicodeDecodeError:
                    raise self.corrupted(line_no + 1, "UTF-8이 아닌 바이트가 포함됨") from None
                line_no += 1
                text = line.strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise self.corrupted(line_no, f"JSON 해석 실패({exc.msg})") from None
                if not isinstance(record, dict):
                    raise self.corrupted(line_no, "객체({...}) 형식이 아님")
                yield line_no, record

    def corrupted(self, line_no: int, reason: str) -> StorageError:
        return StorageError(
            f"{self.path.name} {line_no}번째 줄이 손상되었습니다: {reason}",
            f"'backup restore'로 백업에서 복구하거나, {self.path} 파일의 해당 줄을 직접 수정하세요.",
        )

    def append(self, records: Iterable[Record]) -> int:
        """레코드들을 파일 끝에 추가하고 디스크에 반영한다. 추가한 건수를 돌려준다."""
        lines = [_dumps(record) for record in records]
        if not lines:
            return 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        needs_newline = self._ends_without_newline()
        with self.path.open("a", encoding=ENCODING, newline="\n") as fh:
            if needs_newline:  # 이전 쓰기가 줄 중간에서 끊긴 경우 새 줄에서 시작
                fh.write("\n")
            fh.write("".join(line + "\n" for line in lines))
            fh.flush()
            os.fsync(fh.fileno())
        return len(lines)

    def rewrite(self, records: Iterable[Record], should_commit: Callable[[], bool] | None = None) -> bool:
        """records로 파일 내용을 원자적으로 교체한다. 교체했으면 True.

        records는 이 파일 자체를 읽는 제너레이터여도 된다:
        임시 파일에 모두 쓴 다음(원본 읽기가 끝나 닫힌 뒤) 교체하기 때문이다.
        should_commit이 주어지면 다 쓴 뒤 호출해 False일 때 임시 파일을 버린다
        (변경이 없으면 원본을 건드리지 않기 위함).
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.stem}.", suffix=".tmp", dir=self.path.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding=ENCODING, newline="\n") as fh:
                for record in records:
                    fh.write(_dumps(record) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            if should_commit is not None and not should_commit():
                tmp_path.unlink(missing_ok=True)
                return False
            try:
                _replace_with_retry(tmp_path, self.path)
            except PermissionError:
                raise StorageError(
                    f"파일을 쓸 수 없습니다: {self.path}",
                    "읽기 전용 속성이 아닌지, 다른 프로그램(엑셀/편집기)에서 열려 있지 않은지 확인하세요.",
                ) from None
            return True
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def is_empty(self) -> bool:
        return next(self.iter_records(), None) is None

    def _ends_without_newline(self) -> bool:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return False
        with self.path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"


def _dumps(record: Record) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _replace_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
    """os.replace는 원자적이다. Windows에서 백신/인덱서가 잠깐 파일을 잡는 경우를 위해 재시도한다."""
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


# ---------------------------------------------------------------------------
# 타입이 있는 테이블 (레코드 <-> 모델 변환)
# ---------------------------------------------------------------------------


T = TypeVar("T")


class JsonlTable(Generic[T]):
    """JsonlFile 위에 모델 변환(from_dict/to_dict)을 얹은 공통 저장소."""

    def __init__(
        self,
        path: Path,
        decode: Callable[[Record], T],
        encode: Callable[[T], Record],
    ) -> None:
        self.file = JsonlFile(path)
        self._decode = decode
        self._encode = encode

    @property
    def path(self) -> Path:
        return self.file.path

    def stream(self) -> Iterator[T]:
        """모델 객체를 한 건씩 yield 한다."""
        for line_no, record in self.file.iter_records():
            try:
                yield self._decode(record)
            except AppError as exc:
                raise self.file.corrupted(line_no, exc.message) from None

    def append(self, items: Iterable[T]) -> int:
        return self.file.append(self._encode(item) for item in items)

    def rewrite_map(self, fn: Callable[[T], T | None]) -> int:
        """모든 항목에 fn을 적용해 원자적으로 재작성한다.

        fn이 None을 돌려주면 삭제, 다른 객체를 돌려주면 교체.
        변경(교체/삭제)된 건수를 돌려준다. 변경이 없으면 파일을 건드리지 않는다.
        """
        changed = 0

        def generate() -> Iterator[Record]:
            nonlocal changed
            for item in self.stream():
                result = fn(item)
                if result is None:
                    changed += 1
                    continue
                if result != item:
                    changed += 1
                yield self._encode(result)

        # 한 번의 스트리밍으로 임시 파일을 쓰고, 바뀐 것이 없으면 교체하지 않는다
        self.file.rewrite(generate(), should_commit=lambda: changed > 0)
        return changed

    def replace_all(self, items: Iterable[T]) -> None:
        self.file.rewrite(self._encode(item) for item in items)


# ---------------------------------------------------------------------------
# 도메인 저장소
# ---------------------------------------------------------------------------


class SequenceStore:
    """id 발급용 일련번호. 삭제된 id가 재사용되지 않도록 마지막 번호를 별도 보관한다."""

    def __init__(self, path: Path) -> None:
        self.file = JsonlFile(path)

    def current(self, name: str) -> int:
        for line_no, record in self.file.iter_records():
            if record.get("name") == name:
                return self._last(line_no, record)
        return 0

    def _last(self, line_no: int, record: Record) -> int:
        value = record.get("last", 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise self.file.corrupted(line_no, f"'last' 값이 0 이상의 정수가 아님: {value!r}")
        return value

    def reserve(self, name: str, count: int, floor: int = 0) -> int:
        """count개의 번호를 예약하고 첫 번호를 돌려준다. floor는 이미 사용 중인 최대 번호."""
        records: list[Record] = []
        stored = 0
        for line_no, record in self.file.iter_records():  # 시퀀스 종류 수만큼(몇 줄)만 존재
            records.append(record)
            if record.get("name") == name:
                stored = self._last(line_no, record)
        last = max(floor, stored)
        start = last + 1
        updated = [r for r in records if r.get("name") != name]
        updated.append({"name": name, "last": last + count})
        self.file.rewrite(updated)
        return start


class TransactionRepository:
    """거래 내역 저장소 (transactions.jsonl)."""

    SEQ_NAME = "transaction"

    def __init__(self, path: Path, sequences: SequenceStore) -> None:
        self.table: JsonlTable[Transaction] = JsonlTable(path, Transaction.from_dict, Transaction.to_dict)
        self.sequences = sequences

    def stream(self) -> Iterator[Transaction]:
        """파일 순서대로 거래를 한 건씩 yield 한다."""
        yield from self.table.stream()

    def get(self, tx_id: str) -> Transaction | None:
        return next((tx for tx in self.stream() if tx.id == tx_id), None)

    def add_many(self, drafts: list[TransactionDraft]) -> list[Transaction]:
        """id를 발급해 한 번에 추가한다. 검증은 호출 전에 끝나 있어야 한다."""
        if not drafts:
            return []
        floor = max((tx_id_seq(tx.id) for tx in self.stream()), default=0)
        start = self.sequences.reserve(self.SEQ_NAME, len(drafts), floor)
        created = [draft.with_id(format_tx_id(start + i)) for i, draft in enumerate(drafts)]
        self.table.append(created)
        return created

    def add(self, draft: TransactionDraft) -> Transaction:
        return self.add_many([draft])[0]

    def update(self, tx: Transaction) -> bool:
        found = False

        def apply(item: Transaction) -> Transaction:
            nonlocal found
            if item.id == tx.id and not found:  # 손으로 편집해 id가 중복돼도 한 건만 바꾼다
                found = True
                return tx
            return item

        self.table.rewrite_map(apply)
        return found

    def delete(self, tx_id: str) -> Transaction | None:
        """거래를 삭제하고 삭제된 거래를 돌려준다. 없으면 None (파일은 그대로)."""
        removed: Transaction | None = None

        def drop(item: Transaction) -> Transaction | None:
            nonlocal removed
            if item.id == tx_id and removed is None:  # 중복 id가 있어도 한 건만 삭제
                removed = item
                return None
            return item

        self.table.rewrite_map(drop)
        return removed

    def count_by_category(self, category: str) -> int:
        return sum(1 for tx in self.stream() if tx.category == category)

    def reassign_category(self, old: str, new: str) -> int:
        return self.table.rewrite_map(lambda tx: replace(tx, category=new) if tx.category == old else tx)


class CategoryStore:
    """카테고리 저장소 (categories.jsonl)."""

    def __init__(self, path: Path) -> None:
        self.table: JsonlTable[Category] = JsonlTable(path, Category.from_dict, Category.to_dict)

    def names(self) -> list[str]:
        return [c.name for c in self.table.stream()]

    def exists(self, name: str) -> bool:
        return any(c.name == name for c in self.table.stream())

    def add(self, name: str) -> None:
        self.table.append([Category(name)])

    def remove(self, name: str) -> bool:
        return self.table.rewrite_map(lambda c: None if c.name == name else c) > 0

    def is_empty(self) -> bool:
        return self.table.file.is_empty()

    def seed_defaults(self) -> list[str]:
        self.table.replace_all(Category(name) for name in DEFAULT_CATEGORIES)
        return list(DEFAULT_CATEGORIES)


class BudgetStore:
    """월 예산 저장소 (budgets.jsonl). 월마다 1건(upsert)."""

    def __init__(self, path: Path) -> None:
        self.table: JsonlTable[Budget] = JsonlTable(path, Budget.from_dict, Budget.to_dict)

    def get(self, month: str) -> Budget | None:
        return next((b for b in self.table.stream() if b.month == month), None)

    def all(self) -> list[Budget]:
        return sorted(self.table.stream(), key=lambda b: b.month)

    def set(self, budget: Budget) -> bool:
        """저장한다. 기존 예산을 덮어썼으면 True."""
        existing = [b for b in self.table.stream() if b.month != budget.month]
        replaced = self.get(budget.month) is not None
        existing.append(budget)
        self.table.replace_all(sorted(existing, key=lambda b: b.month))
        return replaced

    def remove(self, month: str) -> bool:
        return self.table.rewrite_map(lambda b: None if b.month == month else b) > 0


class RecurringStore:
    """반복 내역 규칙 저장소 (recurring.jsonl)."""

    SEQ_NAME = "recurring"

    def __init__(self, path: Path, sequences: SequenceStore) -> None:
        self.table: JsonlTable[RecurringRule] = JsonlTable(path, RecurringRule.from_dict, RecurringRule.to_dict)
        self.sequences = sequences

    def all(self) -> list[RecurringRule]:
        return list(self.table.stream())

    def get(self, rule_id: str) -> RecurringRule | None:
        return next((r for r in self.table.stream() if r.id == rule_id), None)

    def next_id(self) -> str:
        floor = max((recurring_id_seq(r.id) for r in self.table.stream()), default=0)
        return format_recurring_id(self.sequences.reserve(self.SEQ_NAME, 1, floor))

    def add(self, rule: RecurringRule) -> None:
        self.table.append([rule])

    def update(self, rule: RecurringRule) -> bool:
        return self.table.rewrite_map(lambda r: rule if r.id == rule.id else r) > 0

    def remove(self, rule_id: str) -> bool:
        return self.table.rewrite_map(lambda r: None if r.id == rule_id else r) > 0

    def count_by_category(self, category: str) -> int:
        return sum(1 for r in self.table.stream() if r.category == category)

    def reassign_category(self, old: str, new: str) -> int:
        return self.table.rewrite_map(lambda r: replace(r, category=new) if r.category == old else r)


# ---------------------------------------------------------------------------
# 저장소 묶음 + 초기화
# ---------------------------------------------------------------------------


class Storage:
    """데이터 폴더 하나에 대한 저장소 묶음."""

    def __init__(self, data_dir: Path) -> None:
        self.paths = DataPaths(data_dir)
        self.sequences = SequenceStore(self.paths.sequences)
        self.transactions = TransactionRepository(self.paths.transactions, self.sequences)
        self.categories = CategoryStore(self.paths.categories)
        self.budgets = BudgetStore(self.paths.budgets)
        self.recurring = RecurringStore(self.paths.recurring, self.sequences)

    def initialize(self) -> list[str]:
        """저장 파일이 없으면 만들고, 카테고리가 비어 있으면 기본 카테고리를 생성한다(안 A).

        사용자에게 보여줄 안내 메시지 목록을 돌려준다.
        """
        notices: list[str] = []
        root = self.paths.root
        if root.exists() and not root.is_dir():
            raise StorageError(f"데이터 경로가 폴더가 아닙니다: {root}", "-data-dir 옵션으로 폴더 경로를 지정하세요.")
        if not root.exists():
            root.mkdir(parents=True)
            notices.append(f"데이터 폴더를 생성했습니다: {root}")
        created = [p.name for p in self.paths.data_files() if JsonlFile(p).ensure_exists()]
        if created and len(created) < len(self.paths.data_files()):
            notices.append(f"누락된 저장 파일을 생성했습니다: {', '.join(created)}")
        if self.categories.is_empty():
            names = self.categories.seed_defaults()
            notices.append(f"카테고리가 비어 있어 기본 카테고리를 생성했습니다: {', '.join(names)}")
        return notices
