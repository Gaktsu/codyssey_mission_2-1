# 콘솔 가계부 (`budget_app`)

파일(JSONL) 기반으로 수입/지출을 기록하는 콘솔 가계부입니다.
거래 추가/조회/검색/수정/삭제, 월별 요약, 예산 경고, 카테고리 관리, CSV 가져오기/내보내기를 지원하고,
보너스로 백업/복구와 반복 내역(월급·월세 자동 생성)을 제공합니다.

- Python 3.10 이상, **표준 라이브러리만 사용** (`pip install` 불필요)
- 저장 파일은 제너레이터로 **한 줄씩 스트리밍** 처리 (20만 건·25MB 파일에서 `list` 최대 메모리 약 1.7MB)
- 수정/삭제는 **임시 파일 → fsync → `os.replace`** 로 원자적 교체
- 오류는 스택트레이스 대신 `[오류] 원인` + `[힌트] 해결 방법`으로 출력하고, 0이 아닌 종료 코드를 돌려줍니다

---

## 1. 실행 방법

```bash
# 저장소 루트(budget_app 폴더가 있는 곳)에서
python -m budget_app <command> [options]

python -m budget_app -help            # 전체 명령 목록
python -m budget_app <command> -help  # 명령별 사용법 (모든 명령 지원)
```

### 옵션 표기
- 옵션은 리눅스 표준에 맞춰 **`-` 한 개로 통일**합니다. 예: `-help`, `-limit`, `-from`, `-to`, `-month`
- 편의를 위해 같은 옵션의 `--` 표기(`--limit` 등)도 함께 받습니다.
- 옵션 약어(`-lim` 등)는 받지 않습니다. 알 수 없는 인자를 주면 해당 명령의 `-help`를 안내합니다.

### 공통 옵션 (명령 앞/뒤 어디에 써도 됨)
| 옵션 | 설명 |
| --- | --- |
| `-data-dir DIR` | 저장 폴더 지정 (기본 `./data`). 환경변수 `BUDGET_APP_DATA_DIR`로도 지정 가능 |
| `-verbose` | 실행 로그와 명령 소요 시간을 화면(stderr)에도 출력 |
| `-help` | 사용법 출력 |
| `-version` | 버전 출력 |

---

## 2. 저장 파일 위치와 형식

- **위치**: 기본 `./data/` (실행한 현재 폴더 기준). `-data-dir`로 변경할 수 있습니다.
- **형식**: **JSONL**(JSON Lines). UTF-8, 한 줄에 레코드 1건입니다.

| 파일 | 내용 | 레코드 예시 |
| --- | --- | --- |
| `transactions.jsonl` | 거래 내역 | `{"id":"TX-000012","type":"expense","date":"2024-01-15","amount":15000,"category":"food","memo":"점심","tags":["meal"]}` |
| `categories.jsonl` | 카테고리 | `{"name":"food"}` |
| `budgets.jsonl` | 월 예산 (월마다 1건) | `{"month":"2024-01","amount":500000}` |
| `recurring.jsonl` | 반복 내역 규칙 (보너스) | `{"id":"RC-0001","type":"income","day":25,"amount":3000000,"category":"salary","memo":"월급","tags":[],"applied_months":["2024-01"]}` |
| `sequences.jsonl` | id 일련번호 (삭제된 id 재사용 방지) | `{"name":"transaction","last":12}` |
| `app.log` | 실행 로그 (데코레이터가 기록) | `2024-01-15 09:30:00,123 INFO start cmd_add` |
| `backups/<YYYYMMDD-HHMMSS>/` | 백업 폴더 (보너스) | 위 데이터 파일 사본 |

### 첫 실행 (저장 파일이 없을 때)
- 데이터 폴더와 저장 파일을 **자동으로 생성**하고 `[안내]` 메시지를 출력합니다.
- 카테고리 파일이 비어 있으면 **기본 카테고리를 자동 생성**합니다 (미션의 *안 A*):
  `food, transport, rent, salary, shopping, utilities, health, etc`
  (카테고리를 모두 삭제해 파일이 비면 다음 실행 때 기본 카테고리가 다시 생성됩니다.)

### 데이터 모델 (`Transaction`)
| 필드 | 타입 | 규칙 |
| --- | --- | --- |
| `id` | str | `TX-000001` 형식, 자동 발급, 유일 (입력할 때는 `TX-12`나 `12`도 허용) |
| `type` | `income` / `expense` | 그 외 값은 거부 |
| `date` | `YYYY-MM-DD` | 실제 존재하는 날짜만 허용 (`2024-02-30` 거부) |
| `amount` | int | 양의 정수 (0, 음수, 소수 거부. 입력할 때 `15,000` 표기 허용) |
| `category` | str | 등록된 카테고리만 허용, 소문자로 정규화 |
| `memo` | str | 선택, 200자 이하, 한 줄 |
| `tags` | list[str] | 선택, 쉼표로 구분해 입력, 소문자 정규화와 중복 제거 |

---

## 3. 주요 명령 예시

### add: 거래 추가 (대화형)
```
$ python -m budget_app add
거래를 추가합니다. (Ctrl+C로 취소)
날짜(YYYY-MM-DD): 2024-13-40
[오류] 존재하지 않는 날짜입니다: '2024-13-40'
[힌트] 월은 01~12, 일은 해당 월의 범위 안이어야 합니다. 예: 2024-01-15
날짜(YYYY-MM-DD): 2024-01-15
타입(income/expense): expense
카테고리: cafe
[오류] 등록되지 않은 카테고리입니다: 'cafe'
[힌트] 등록된 카테고리: food, transport, rent, salary, shopping, utilities, health, etc
'cafe' 카테고리를 새로 등록할까요? (y/N): n
카테고리: food
금액(양수): 15000
메모(선택): 점심
태그(쉼표로 구분, 없으면 엔터): meal
[저장 완료] id=TX-000012
```
- 잘못된 값을 넣으면 이유를 보여주고 **같은 항목을 다시 묻습니다** (5회 연속 실패하면 취소).
- 등록되지 않은 카테고리를 넣으면 목록을 보여주고 **바로 등록할지** 묻습니다.

### list: 목록 (최신순)
```
$ python -m budget_app list -limit 3
ID        | 날짜       | 타입    | 카테고리  | 금액      | 메모 | 태그
----------+------------+---------+-----------+-----------+------+-----
TX-000012 | 2024-01-15 | expense | food      |    15,000 | 점심 | meal
TX-000011 | 2024-01-14 | income  | salary    | 3,000,000 |      |
TX-000010 | 2024-01-12 | expense | transport |    20,000 |      |
-- 최신순 (전체 12건 중 최신 3건)
```
- `-limit N`: 기본 20, `0`이면 전체를 출력합니다.
- 최신순 기준은 날짜 내림차순이고, 같은 날짜면 나중에 등록한 거래가 먼저입니다.

### search: 조건 검색 (최신순, 조건은 AND)
```bash
python -m budget_app search -from 2024-01-01 -to 2024-01-31
python -m budget_app search -category food -type expense
python -m budget_app search -q 점심            # 메모 부분 일치, 대소문자 무시
python -m budget_app search -tag meal -limit 10
```

### update: 수정 (**옵션 방식으로 고정**, 미션의 *안 A*)
```bash
python -m budget_app update -id TX-000012 -amount 18000 -memo 저녁
python -m budget_app update -id 12 -date 2024-01-16 -category food -tags "meal,dinner"
python -m budget_app update -id 12 -memo "" -tags ""     # 메모/태그 지우기
```
```
[수정 완료] id=TX-000012
  amount: 15000 -> 18000
  memo: 점심 -> 저녁
```
- 지정한 필드만 바뀝니다. 지정할 수 있는 옵션은 `-date -type -category -amount -memo -tags`입니다.
- 없는 id는 `[오류] 없는 데이터입니다: id=...`를 출력하고 종료 코드 3으로 끝납니다.

### delete: 삭제
```
$ python -m budget_app delete -id TX-000012
[삭제 완료] id=TX-000012 (2024-01-15 expense food 15,000원 (점심))

$ python -m budget_app delete -id TX-000999
[오류] 없는 데이터입니다: id=TX-000999
[힌트] 'list' 또는 'search'로 존재하는 id를 확인하세요.
```

### budget + summary: 예산과 월별 요약
```
$ python -m budget_app budget set -month 2024-01 -amount 500000
[저장 완료] 2024-01 예산 500,000원

$ python -m budget_app summary -month 2024-01 -top 3
== 2024-01 월별 요약 ==
총 수입: 3,000,000원
총 지출: 215,000원
잔액: 2,785,000원
거래 건수: 5건
예산: 500,000원 (사용률 43.0%) [#########...........]
남은 예산: 285,000원

지출 TOP 3
1) rent 150,000원 (69.8%)
2) food 45,000원 (20.9%)
3) transport 20,000원 (9.3%)
```
- 예산 사용률이 80% 이상이면 `[주의]`, 100%를 넘으면 `[경고] 예산을 N원 초과했습니다!`를 출력합니다.
- 거래가 없는 달은 `데이터 없음`을 출력합니다.
- `-month`를 생략하면 이번 달, `-top`을 생략하면 5입니다.
- 예산 명령은 `budget set | get | list | remove`입니다.

### category: 카테고리 관리
```
$ python -m budget_app category add
카테고리명: cafe
[저장 완료] category=cafe

$ python -m budget_app category list
- food       (거래 2건)
- transport  (거래 1건)
...

$ python -m budget_app category remove -name food
[오류] 'food' 카테고리를 사용하는 내역이 있어 삭제할 수 없습니다 (거래 2건, 반복 규칙 0건).
[힌트] -replace <카테고리>로 대체 카테고리를 지정하세요. 예: category remove -name food -replace etc

$ python -m budget_app category remove -name food -replace etc
[이동 완료] 거래 2건, 반복 내역 0건: food -> etc
[삭제 완료] category=food
```
- **사용 중인 카테고리 정책**: `-replace` 없이 삭제하면 **삭제를 막습니다**. `-replace`로 대체 카테고리를 지정하면 거래와 반복 규칙을 그 카테고리로 옮긴 뒤 삭제합니다.
- `category add`에서 `-name`을 주면 대화형 입력 없이 바로 등록합니다.

### import / export: CSV
```
$ python -m budget_app export -out export.csv -month 2024-01
[완료] export.csv (12 records)

$ python -m budget_app export -out q1.csv -from 2024-01-01 -to 2024-03-31 -type expense

$ python -m budget_app import -from import.csv
[건너뜀] 4행: 존재하지 않는 날짜입니다: '2024-02-30'
[건너뜀] 5행: 등록되지 않은 카테고리 'cafe' (-create-categories로 자동 등록 가능)
[추가된 id] TX-000013 ~ TX-000017
[완료] imported=5, skipped=2
```

### backup: 백업과 복구 (보너스)
```bash
python -m budget_app backup                                  # = backup create
python -m budget_app backup list
python -m budget_app backup restore -name 20240115-093000    # 확인 질문 후 복구 (-yes로 생략)
```
- 복구 전에 백업 파일이 정상인지 검증하고, **현재 상태를 자동으로 백업**한 뒤 교체합니다.

### recurring: 반복 내역 (보너스)
```bash
python -m budget_app recurring add                  # 대화형: 타입/매월 생성일/카테고리/금액/메모/태그
python -m budget_app recurring list
python -m budget_app recurring apply -month 2024-02 # 해당 월의 거래 생성
python -m budget_app recurring remove -id RC-0001
```
- 같은 월에 `apply`를 여러 번 실행해도 **중복 생성되지 않습니다** (규칙마다 적용한 월을 기록).
- 생성일이 그 달의 말일보다 크면 말일로 맞춥니다 (예: 31일 규칙은 2024-02-29에 생성).

---

## 4. import/export CSV 스키마

UTF-8, **헤더 포함**. 컬럼 순서는 상관없고, 헤더는 대소문자를 구분하지 않습니다.

| column | required | 설명 |
| --- | --- | --- |
| date | Y | `YYYY-MM-DD` |
| type | Y | `income` / `expense` |
| category | Y | 등록된 카테고리 |
| amount | Y | 양수 정수 |
| memo | N | 문자열 |
| tags | N | 쉼표(,)로 구분한 문자열. CSV 안에서는 따옴표로 감쌉니다. 예: `"meal,lunch"` |

```csv
date,type,category,amount,memo,tags
2024-01-14,income,salary,3000000,1월 월급,
2024-01-15,expense,food,15000,점심,"meal,lunch"
```

**import 규칙**
- 행마다 검증합니다. 잘못된 행은 **CSV 줄 번호와 사유를 출력하고 건너뜁니다** (`skipped`).
- 유효한 행은 모두 검증한 뒤 **한 번에 저장**하므로, 중간에 실패해도 일부만 저장되는 일이 없습니다.
- 엑셀에서 저장한 BOM 포함 UTF-8도 읽을 수 있습니다. 빈 줄은 무시하고, 스키마에 없는 컬럼도 무시합니다.
- 같은 컬럼이 헤더에 두 번 이상 있으면 파일 전체를 거부합니다(어느 값을 쓸지 모호하기 때문).
- `-create-categories`를 주면 등록되지 않은 카테고리를 자동으로 등록합니다. 기본 동작은 해당 행을 건너뜁니다.
- `-skip-duplicates`를 주면 기존 거래와 모든 값이 같은 행을 건너뜁니다.

**export 규칙**
- 기간 조건 **`-month YYYY-MM` 또는 `-from/-to` 중 하나 이상이 필수**입니다. 둘을 함께 쓸 수는 없습니다.
- 추가 필터로 `-category -type -q -tag`를 쓸 수 있습니다. 출력은 날짜 오름차순입니다.
- 출력 파일이 이미 있으면 거부합니다. 덮어쓰려면 `-force`를 주세요. 임시 파일에 쓴 뒤 교체합니다.
- export로 만든 파일은 그대로 import할 수 있습니다.

---

## 5. 종료 코드

| 코드 | 의미 |
| --- | --- |
| 0 | 정상 종료 |
| 1 | 일반 오류 (대화형 입력이 중간에 끊김 등) |
| 2 | 입력/옵션 오류 (날짜·금액·타입 형식, 필수 옵션 누락 등) |
| 3 | 없는 데이터 (거래 id, 카테고리, 예산, 백업 등) |
| 4 | 충돌 (중복 카테고리, 사용 중 카테고리 삭제, 이미 있는 출력 파일) |
| 5 | 저장 파일 오류 (손상된 줄, 권한, 디스크 등) |
| 70 | 예상하지 못한 오류 (상세 내용은 `app.log`에 기록) |
| 130 | 사용자 중단 (Ctrl+C) |

---

## 6. 프로젝트 구조와 설계

```
budget_app/
├── __main__.py    # python -m budget_app 진입점
├── cli.py         # [CLI] argparse 파싱, 명령 디스패치, 결과 출력
├── prompts.py     # [CLI] 대화형 입력 (검증 실패 시 재입력)
├── formatting.py  # [CLI] 테이블 정렬 출력 (전각 문자 폭 계산)
├── services.py    # [서비스] 비즈니스 규칙: 검색/요약/예산/카테고리/CSV/백업/반복 내역
├── storage.py     # [저장소] JSONL 파일 I/O: 스트리밍 읽기, 추가, 원자적 재작성
├── models.py      # [모델] dataclass(Transaction, Budget, Category, RecurringRule)와 값 검증
├── decorators.py  # [공통] 예외 처리 / 실행 로그 / 실행 시간 측정 데코레이터
└── errors.py      # [공통] 원인+힌트를 담는 예외 계층과 종료 코드
```

| 계층 | 책임 | 하지 않는 일 |
| --- | --- | --- |
| 모델 | 데이터 구조, 값 검증, dict 변환 | 파일 I/O, 출력 |
| 저장소 | 파일 읽기/쓰기, 원자성, 손상 감지 | 비즈니스 규칙 판단 |
| 서비스 | 규칙 적용 (카테고리 존재, 사용 중 삭제 방지, 예산 계산 등) | `print`, `input` |
| CLI | 인자 파싱, 대화형 입력, 출력 형식 | 파일 직접 접근 |

### 제너레이터 스트리밍
- `JsonlFile.iter_records()`는 파일을 한 줄씩 읽어 `yield`합니다. 상위 계층은 이 제너레이터를 이어 붙여 파이프라인을 만듭니다:
  `iter_records → Transaction 변환(stream) → 조건 필터(filtered) → 집계/정렬`
- `list -limit N`은 `heapq.nlargest(N, 제너레이터)`로 **상위 N건만 메모리에 유지**합니다. 파일 크기와 상관없이 메모리 사용량은 O(N)입니다.
- `summary`는 해당 월 거래를 한 번만 훑으며 합계를 누적합니다(O(카테고리 수)).
- `update`/`delete`도 원본을 스트리밍으로 읽으면서 임시 파일에 바로 씁니다.

### 데코레이터 (공통 관심사 분리)
모든 명령 핸들러에 적용됩니다. 핸들러는 '무엇을 할지'만 담고, 실패 처리·기록·측정은 데코레이터가 맡습니다.
- `@handle_errors`: 모든 예외를 `[오류]/[힌트]` 출력과 종료 코드로 바꿉니다. 스택트레이스는 노출하지 않습니다.
- `@log_execution`: 명령의 시작/성공/실패를 `app.log`에 기록합니다.
- `@timed`: 실행 시간을 측정해 기록합니다. `-verbose`면 화면에도 보여줍니다.

### 저장 안정성
- **원자적 교체**: 수정/삭제/예산 저장/카테고리 삭제는 같은 폴더의 임시 파일에 쓰고, `fsync`한 다음 `os.replace`로 교체합니다. 중간에 실패해도 원본은 그대로 남습니다.
- **손상 감지**: 해석할 수 없는 줄(JSON 오류, UTF-8이 아닌 바이트, 잘못된 필드 값)을 만나면 조용히 건너뛰지 않고 파일명과 줄 번호를 알려줍니다. 건너뛰고 넘어가면 다음 재작성 때 그 줄이 영구히 사라지기 때문입니다.
- **추가 쓰기**: 이전 쓰기가 줄 중간에서 끊겼으면 새 줄에서 시작합니다.
- **id**: 일련번호를 따로 보관해서 삭제된 id가 재사용되지 않습니다.
- **카테고리 대체 삭제**: 내역을 먼저 옮긴 다음 카테고리를 지웁니다. 중간에 실패해도 없는 카테고리를 가리키는 거래가 생기지 않습니다.

### 타입 힌트
모든 함수와 dataclass에 타입 힌트를 붙여 계층 사이의 계약을 명시했습니다. 예시:
- `TransactionService.latest(flt: TransactionFilter | None, limit: int | None) -> list[Transaction]`: limit이 없을 수 있다는 것과 반환 타입이 시그니처에 드러납니다.
- `JsonlTable[T]`(Generic): 같은 저장 로직을 `Transaction`, `Budget`, `Category`, `RecurringRule`에 타입 안전하게 재사용합니다.
- `handle_errors(func: Callable[P, int | None]) -> Callable[P, int]`: `ParamSpec`으로 원래 함수의 인자 시그니처를 보존하면서, 반환값이 항상 종료 코드(int)가 됨을 보장합니다.
