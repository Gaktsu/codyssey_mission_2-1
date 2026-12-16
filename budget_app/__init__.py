"""콘솔 가계부 애플리케이션 패키지.

계층 구조:
    models      - 데이터 구조(dataclass)와 값 검증
    storage     - JSONL 파일 I/O (제너레이터 스트리밍, 원자적 교체)
    services    - 비즈니스 규칙 (검색/요약/예산/카테고리/입출력)
    formatting  - 콘솔 출력 포맷(테이블 정렬)
    prompts     - 대화형 입력
    cli         - 명령행 파싱과 명령 디스패치
    decorators  - 공통 관심사(예외 처리/로그/시간 측정)
    errors      - 사용자에게 보여줄 오류 타입
"""

__version__ = "1.0.0"
