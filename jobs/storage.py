"""
수집 결과를 테이블에 저장하는 모듈.

- 배치 작업이 만든 테이블에만 저장합니다. 파일로 적재한 테이블이나 시스템 테이블과 이름이
  겹치면 거부하여, 이름을 잘못 적어도 기존 데이터를 덮어쓰지 않습니다.
- 수집할 때마다 컬럼 구성이 조금씩 달라질 수 있으므로 새 컬럼은 추가하고, 자료형이 맞지 않으면
  값을 잃지 않는 형식(정수 → 실수 → 문자)으로 넓힙니다.
- 저장이 끝나면 카탈로그에 등록하여 채팅에서 조회할 수 있습니다.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

import pandas as pd
from psycopg2.extras import execute_values

from db.connection import get_cursor
from watcher.loader._utils import df_to_pg_types, sanitize_table_name

logger = logging.getLogger(__name__)

COLLECTED_AT = "collected_at"
MODES = ("append", "replace")
_OWNER_MARK = "databridge:job"  # 배치 작업이 만든 테이블임을 표시하는 COMMENT
_MAX_IDENTIFIER_BYTES = 63      # PostgreSQL 식별자 길이 제한

_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?")
_BLANKS = {"", "-", "–", "—", "N/A", "n/a", "NaN", "null", "None"}


# ============================================
# 값 정리
# ============================================

def infer_types(rows: pd.DataFrame) -> pd.DataFrame:
    """
    문자로 수집한 값을 컬럼 단위로 숫자로 변환.

    모든 값이 숫자인 컬럼만 바꿉니다. 종목코드처럼 0으로 시작하는 번호는 문자로 유지하고,
    '-'나 'N/A'만 섞여 있으면 빈 값으로 봅니다.
    """
    return pd.DataFrame(
        {index: _convert(list(rows.iloc[:, index])) for index in range(rows.shape[1])},
        index=range(len(rows)),
    ).set_axis([str(column) for column in rows.columns], axis=1)


def _convert(values: list) -> pd.Series:
    values = [_to_scalar(value) for value in values]
    filled = [v for v in values if v is not None and not (isinstance(v, str) and v in _BLANKS)]
    if not filled:
        return pd.Series([None] * len(values), dtype=object)

    if all(isinstance(v, bool) for v in filled):
        return pd.Series([v if isinstance(v, bool) else None for v in values], dtype="boolean")
    if all(isinstance(v, datetime) for v in filled):
        return pd.Series(pd.to_datetime(values, utc=True))
    numbers = [_to_number(v) for v in filled]
    if all(n is not None for n in numbers):
        converted = iter(numbers)
        kept = [
            None if v is None or (isinstance(v, str) and v in _BLANKS) else next(converted)
            for v in values
        ]
        integers = all(isinstance(n, int) for n in numbers)
        return pd.Series(kept, dtype="Int64" if integers else "float64")
    return pd.Series([None if v is None else str(v) for v in values], dtype=object)


def _to_scalar(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if value is None or value != value:
        return None
    if hasattr(value, "item"):  # numpy 값
        value = value.item()
    return value.replace("\x00", "").strip() if isinstance(value, str) else value


def _to_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        return value
    text = str(value)
    match = _NUMBER.fullmatch(text)
    if not match:
        return None
    digits = text.lstrip("+-").replace(",", "")
    whole = digits.split(".")[0]
    if len(whole) > 1 and whole.startswith("0"):
        return None
    if len(digits) > 18:  # BIGINT 범위를 넘거나 실수로 바꾸면 값이 달라지는 긴 번호
        return None
    number = text.replace(",", "")
    return float(number) if match.group(1) else int(number)


def _column_names(columns) -> list[str]:
    """컬럼명을 SQL에서 쓸 수 있게 바꾸고 겹치는 이름에는 번호를 붙임."""
    names: list[str] = []
    for column in columns:
        base = _shorten(sanitize_table_name(str(column)), _MAX_IDENTIFIER_BYTES)
        name, number = base, 2
        while name in names or name == COLLECTED_AT:
            suffix = f"_{number}"
            name = _shorten(base, _MAX_IDENTIFIER_BYTES - len(suffix)) + suffix
            number += 1
        names.append(name)
    return names


def _shorten(name: str, limit: int) -> str:
    return name.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


# ============================================
# 저장
# ============================================

def check_table_name(table_name: str):
    """사용할 수 없는 테이블 이름이면 ValueError."""
    if not table_name or sanitize_table_name(table_name) != table_name:
        raise ValueError("테이블 이름은 한글, 영문 소문자, 숫자, 밑줄만 사용하고 숫자로 시작할 수 없습니다.")
    if len(table_name.encode("utf-8")) > _MAX_IDENTIFIER_BYTES:
        raise ValueError("테이블 이름이 너무 깁니다 (한글 21자, 영문 63자 이하).")


def check_writable(table_name: str):
    """이미 있는 테이블인데 배치 수집으로 만든 것이 아니면 ValueError."""
    with get_cursor() as cur:
        _find_table(cur, table_name)


def _find_table(cur, table_name: str) -> Optional[int]:
    """배치 수집으로 만든 테이블의 oid. 없으면 None, 다른 용도의 테이블이면 ValueError."""
    cur.execute(
        "SELECT c.oid, obj_description(c.oid, 'pg_class') FROM pg_class c "
        "WHERE c.relnamespace = 'public'::regnamespace AND c.relname = %s",
        (table_name,),
    )
    found = cur.fetchone()
    if not found:
        cur.execute(
            "SELECT 1 FROM catalog_tables WHERE table_name = %s AND load_status <> 'loaded'", (table_name,)
        )
        if cur.fetchone():
            raise ValueError(f"'{table_name}'은(는) 파일에서 등록한 테이블과 이름이 같습니다. 다른 이름을 사용해 주세요.")
        return None
    if found[1] != _OWNER_MARK:
        raise ValueError(
            f"'{table_name}'은(는) 배치 수집으로 만든 테이블이 아니어서 저장할 수 없습니다. 다른 이름을 사용해 주세요."
        )
    return found[0]


def save_rows(rows: pd.DataFrame, table_name: str, job_name: str, mode: str = "append") -> int:
    """
    수집한 행을 저장하고 카탈로그에 등록.

    Args:
        mode: 'append'는 이전 수집 결과에 누적, 'replace'는 최신 결과만 유지.

    Returns: 저장한 행 수.
    """
    check_table_name(table_name)
    if mode not in MODES:
        raise ValueError(f"알 수 없는 저장 방식: {mode}")
    if rows is None or rows.empty:
        # replace에서 빈 결과를 저장하면 기존 데이터만 사라지므로 실패로 처리
        raise ValueError("수집된 데이터가 없습니다.")

    rows = infer_types(rows)
    rows.columns = _column_names(rows.columns)
    rows[COLLECTED_AT] = pd.Series([datetime.now(timezone.utc)] * len(rows), index=rows.index)

    with get_cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"job_table:{table_name}",))
        types = _prepare_table(cur, table_name, rows)
        if mode == "replace":
            cur.execute(f'DELETE FROM "{table_name}"')
        names = [name for name in rows.columns if name in types]
        records = [
            tuple(_to_db(value, types[name]) for name, value in zip(names, row))
            for row in rows[names].itertuples(index=False, name=None)
        ]
        columns_sql = ", ".join(f'"{name}"' for name in names)
        execute_values(cur, f'INSERT INTO "{table_name}" ({columns_sql}) VALUES %s', records, page_size=1000)
        cur.execute(f'SELECT COUNT(*) FROM "{table_name}"')
        total = cur.fetchone()[0]

    from catalog.catalog import register_table
    register_table(
        table_name=table_name,
        source_file=f"job:{job_name}",
        file_type="job",
        row_count=total,
        column_count=len(types),
        columns_json=[{"name": name, "type": type_} for name, type_ in types.items()],
        description=f"[배치 수집] {job_name}",
        data_category="statistics",
        tags=["배치수집", job_name],
        column_descriptions={COLLECTED_AT: "수집 시각"},
    )
    logger.info(f"Job rows saved: {table_name} (+{len(records)}, total {total})")
    return len(records)


def _to_db(value: Any, type_: str) -> Any:
    if pd.isna(value):
        return None
    if hasattr(value, "item"):  # psycopg2는 numpy 값을 받지 않음
        value = value.item()
    return str(value) if type_ == "TEXT" else value


def _prepare_table(cur, table_name: str, rows: pd.DataFrame) -> dict[str, str]:
    """테이블을 만들거나 새 데이터에 맞게 넓히고 {컬럼명: 자료형}을 반환."""
    # 값이 하나도 없는 컬럼은 자료형을 알 수 없으므로, 값이 들어올 때 추가
    empty = {name for name in rows.columns if rows[name].isna().all()}
    incoming = {name: type_ for name, type_ in df_to_pg_types(rows) if name not in empty}

    oid = _find_table(cur, table_name)
    if oid is None:
        definitions = ", ".join(f'"{name}" {type_}' for name, type_ in incoming.items())
        cur.execute(f'CREATE TABLE "{table_name}" ({definitions})')
        cur.execute(f'COMMENT ON TABLE "{table_name}" IS %s', (_OWNER_MARK,))
        return incoming

    cur.execute(
        "SELECT attname, upper(format_type(atttypid, atttypmod)) FROM pg_attribute "
        "WHERE attrelid = %s AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
        (oid,),
    )
    current = {
        name: "TIMESTAMPTZ" if type_ == "TIMESTAMP WITH TIME ZONE" else type_
        for name, type_ in cur.fetchall()
    }
    for name, type_ in incoming.items():
        if name not in current:
            cur.execute(f'ALTER TABLE "{table_name}" ADD COLUMN "{name}" {type_}')
            current[name] = type_
        elif current[name] != type_ and current[name] != "TEXT":
            if current[name] == "DOUBLE PRECISION" and type_ == "BIGINT":
                continue
            wider = "DOUBLE PRECISION" if (current[name], type_) == ("BIGINT", "DOUBLE PRECISION") else "TEXT"
            cur.execute(f'ALTER TABLE "{table_name}" ALTER COLUMN "{name}" TYPE {wider} USING "{name}"::{wider}')
            logger.info(f"Column widened: {table_name}.{name} {current[name]} -> {wider}")
            current[name] = wider
    return current
