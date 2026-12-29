"""SQL이 참조하는 테이블 이름을 찾는 모듈 (DB 의존 없음)."""

import re

import sqlglot
from sqlglot import exp

# 해석할 수 없는 SQL에 쓰는 대체 패턴. 스키마 접두어(public.sales)는 건너뛰고 테이블명만 찾음
_FALLBACK = re.compile(
    r'\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+(?:"?\w+"?\.)?"?(\w+)"?', re.IGNORECASE,
)


def referenced_tables(sql: str) -> list[str]:
    """SQL에 나오는 public 테이블 이름을 소문자로, 중복 없이 반환. WITH로 만든 이름은 제외합니다."""
    try:
        statements = [s for s in sqlglot.parse(sql, dialect="postgres") if s is not None]
    except Exception:  # 파서는 다양한 예외를 발생시킴
        statements = []
    if not statements or any(isinstance(s, exp.Command) for s in statements):
        return list(dict.fromkeys(name.lower() for name in _FALLBACK.findall(sql)))

    names: dict[str, None] = {}
    for statement in statements:
        ctes = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE)}
        for table in statement.find_all(exp.Table):
            name = table.name.lower()
            if name and name not in ctes and table.db.lower() in ("", "public"):
                names[name] = None
    return list(names)
