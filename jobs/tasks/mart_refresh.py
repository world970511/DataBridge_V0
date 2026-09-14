"""
마트 갱신 작업 — 저장해 둔 SQL로 마트를 다시 만들어 교체.

임시 테이블에 먼저 만든 뒤 한 번에 바꾸므로, 실패하면 기존 마트가 그대로 남습니다.
갱신한 마트는 카탈로그에 등록되어 채팅에서 바로 조회할 수 있습니다.
"""

import re
import uuid

import pandas as pd

from db.connection import get_cursor
from jobs.tasks import JobContext, Param, task

_CREATE = re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?\"?(\w+)\"?", re.IGNORECASE)
_NOW = re.compile(
    r"\bCURRENT_DATE\b|\b(?:NOW\s*\(\s*\)|CURRENT_TIMESTAMP\b(?:\s*\(\s*\d\s*\))?|LOCALTIMESTAMP\b)"
    r"(?!\s*AT\s+TIME\s+ZONE)", re.IGNORECASE,
)


def mart_name(sql: str) -> str:
    match = _CREATE.match(sql)
    return match.group(1).lower() if match else ""


def _use_local_time(sql: str) -> str:
    """
    CURRENT_DATE와 NOW()를 스케줄러 시간대 기준으로 바꿈.

    DB는 UTC라서 한국 시각 오전 9시 전에 실행하면 '오늘'이 하루 전 날짜가 됩니다.
    """
    from jobs.scheduler import get_timezone

    now = f"(NOW() AT TIME ZONE '{get_timezone()}')"

    def replace(match: re.Match) -> str:
        return f"{now}::date" if match.group().upper() == "CURRENT_DATE" else now

    # 홀수 번째 조각은 따옴표 안의 값
    parts = re.split(r"('(?:[^']|'')*')", sql)
    return "".join(part if index % 2 else _NOW.sub(replace, part) for index, part in enumerate(parts))


def _connect_external():
    """외부 DB 연결은 화면에서만 초기화되므로 worker에서 실행할 때 연결."""
    from db.external.registry import list_external_dbs, register_from_settings

    if not list_external_dbs():
        register_from_settings()


def _check(params: dict):
    from agent.tools.create_mart import _validate_mart_sql
    from config.settings import get_settings

    problem = _validate_mart_sql(params["sql"])
    if problem:
        raise ValueError(problem)
    prefix = get_settings().agent.mart_prefix
    name = mart_name(params["sql"])
    if not name.startswith(prefix.lower()):
        raise ValueError(f"마트 이름은 '{prefix}'로 시작해야 합니다.")
    if len(name.encode("utf-8")) > 63:
        raise ValueError("마트 이름이 너무 깁니다 (한글 21자, 영문 63자 이하).")


def preview(params: dict) -> pd.DataFrame:
    from agent.tools.create_mart import _extract_select_from_create
    from agent.tools.query_db import execute_select

    _connect_external()
    result = execute_select(_use_local_time(_extract_select_from_create(params["sql"])))
    if not result["success"]:
        raise ValueError(result["error"])
    return pd.DataFrame(result["data"])


@task(
    "mart_refresh",
    "마트 갱신",
    params=[Param(
        "sql", "마트 SQL", required=True, multiline=True,
        help="CREATE TABLE mart_이름 AS SELECT ... 형식. 실행할 때마다 마트를 새 결과로 교체합니다. "
             "CURRENT_DATE와 NOW()는 스케줄러 시간대 기준입니다.",
    )],
    preview=preview,
    check=_check,
)
def run(job: JobContext) -> int:
    from agent.tools.create_mart import _execute_mart_sql
    from catalog.catalog import register_table

    sql = job.params["sql"]
    name = mart_name(sql)
    _check_replaceable(name)
    _connect_external()

    temporary = f"mart_tmp_{uuid.uuid4().hex[:12]}"
    try:
        result = _execute_mart_sql(_CREATE.sub(f"CREATE TABLE {temporary}", _use_local_time(sql), count=1), temporary)
        if not result["success"]:
            raise ValueError(result["error"])
        with get_cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS public."{name}"')
            cur.execute(f'ALTER TABLE public."{temporary}" RENAME TO "{name}"')
            cur.execute(f'SELECT COUNT(*) FROM public."{name}"')
            rows = cur.fetchone()[0]
            cur.execute(
                "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
                (f'public."{name}"',),
            )
            columns = [{"name": column, "type": type_} for column, type_ in cur.fetchall()]
    finally:
        with get_cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS public."{temporary}"')

    register_table(
        table_name=name,
        source_file=f"job:{job.job_name}",
        file_type="mart",
        row_count=rows,
        column_count=len(columns),
        columns_json=columns,
        description=f"[마트] {job.description or job.job_name}",
        data_category="statistics",
        tags=["mart", "배치갱신"],
    )
    return rows


def _check_replaceable(name: str):
    """마트로 등록되지 않은 테이블은 이름이 같아도 지우지 않음."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT c.file_type FROM pg_class t LEFT JOIN catalog_tables c ON c.table_name = t.relname "
            "WHERE t.relnamespace = 'public'::regnamespace AND t.relname = %s "
            "UNION ALL SELECT file_type FROM catalog_tables WHERE table_name = %s AND load_status <> 'loaded'",
            (name, name),
        )
        found = cur.fetchone()
    if found and found[0] != "mart":
        raise ValueError(f"'{name}'은(는) 마트로 등록된 테이블이 아니어서 교체할 수 없습니다. 다른 이름을 사용해 주세요.")
