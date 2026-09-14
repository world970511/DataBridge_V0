"""
처음 사용할 때 파일을 DB에 적재하는 모듈.

새 CSV/Excel은 카탈로그에 컬럼과 설명만 등록하고(load_status='pending'), 채팅, 마트, 배치,
승인된 SQL이 그 테이블을 처음 사용할 때 이 모듈이 실제 테이블을 만듭니다.

    pending : 등록만 한 상태. DB에 테이블이 없음
    loaded  : 적재 완료. 이후 파일이 바뀌면 watcher가 바로 다시 적재
    failed  : 적재 실패. 쿼리마다 재시도하지 않고 데이터 관리 화면에서 재시도

SQL을 실행하는 함수(execute_select, execute_auto_write, run_admin_sql 등)가 실행 직전에
ensure_loaded()를 호출하므로 호출하는 쪽에서는 적재 여부를 신경 쓰지 않아도 됩니다.
"""

import logging
from contextlib import contextmanager
from pathlib import Path

import psycopg2

from catalog.catalog import (
    get_table_info,
    get_table_load_status,
    get_tables_by_source,
    update_load_status,
)
from config.settings import get_settings
from db.connection import execute_query
from db.sql_tables import referenced_tables

logger = logging.getLogger(__name__)

NOT_LOADED = ("pending", "failed")


class TableNotReady(ValueError):
    """적재하지 못해 사용할 수 없는 테이블. 메시지는 사용자에게 그대로 보여줍니다."""


@contextmanager
def source_lock(source_file: str):
    """
    같은 파일을 UI와 worker가 동시에 적재하지 않도록 잠금.

    적재하는 동안 유지하므로, 기다리는 요청이 연결 풀을 다 차지하지 않게 별도로 연결합니다.
    """
    db = get_settings().db
    conn = psycopg2.connect(
        host=db.host, port=db.port, dbname=db.name, user=db.user, password=db.password,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (f"load:{source_file}",))
        yield
    finally:
        conn.close()


def has_table(file_path: str, file_type: str) -> bool:
    """이 파일로 만드는 테이블이 DB에 하나라도 있는지 확인."""
    if file_type == "excel":
        from watcher.loader.excel_loader import get_table_names
        names = get_table_names(file_path)
    else:
        from watcher.loader._utils import sanitize_table_name
        names = [sanitize_table_name(Path(file_path).stem)]
    names += [table["table_name"] for table in get_tables_by_source(file_path)]
    return bool(execute_query(
        "SELECT 1 FROM unnest(%s::text[]) AS n "
        "WHERE to_regclass(format('public.%%I', n)) IS NOT NULL LIMIT 1",
        (names,),
    ))


def load_table(table_name: str) -> dict:
    """
    등록만 된 테이블을 원본 파일에서 적재. 이미 적재된 테이블은 건드리지 않습니다.

    Returns: {"success": bool, "table_name": str, "message": str, "row_count": int | None}
    """
    info = get_table_info(table_name)
    if not info:
        return _result(False, table_name, f"카탈로그에 '{table_name}' 테이블이 등록되어 있지 않습니다.")
    if info["load_status"] in NOT_LOADED:
        with source_lock(info["source_file"]):
            # 기다리는 동안 다른 요청이 적재했으면 다시 만들지 않음
            if get_table_load_status(table_name) in NOT_LOADED:
                try:
                    error = _load_from_source(info)
                except Exception as e:
                    logger.exception(f"On-demand load failed: {table_name}")
                    error = f"'{table_name}' 테이블을 적재하지 못했습니다: {str(e)[:200]}"
                if error:
                    update_load_status(table_name, "failed")
                    return _result(False, table_name, error)
        info = get_table_info(table_name) or info
    rows = info.get("row_count") or 0
    return _result(True, table_name, f"'{table_name}' 테이블을 사용할 수 있습니다 ({rows:,}행).", rows)


def _result(success: bool, table_name: str, message: str, row_count: int = None) -> dict:
    return {"success": success, "table_name": table_name, "message": message, "row_count": row_count}


def _load_from_source(info: dict) -> str | None:
    """원본 파일을 적재하고 실패하면 오류 메시지를 반환."""
    from watcher.file_state import compute_hash, get_recorded_hash, mark_loaded

    table_name, source, file_type = info["table_name"], info["source_file"], info["file_type"]
    if not Path(source).is_file():
        return f"원본 파일을 찾을 수 없습니다: {source}"

    tables = get_tables_by_source(source)
    waiting = {t["table_name"] for t in tables if t["load_status"] in NOT_LOADED}
    content_hash = compute_hash(source)
    options = {
        "data_category": info.get("data_category") or "statistics",
        # 등록할 때와 내용이 같으면 그때 만든 설명을 유지
        "refresh_metadata": content_hash != get_recorded_hash(source),
    }
    logger.info(f"On-demand loading: {table_name} from {source}")
    if file_type == "csv":
        from watcher.loader.csv_loader import load_csv
        loaded = {load_csv(source, **options)}
    elif file_type == "excel":
        # 이미 적재된 시트는 DB에서 수정했을 수 있으므로 제외
        from watcher.loader.excel_loader import load_excel
        loaded = set(load_excel(source, only=waiting, **options))
    else:
        return f"지원하지 않는 파일 유형입니다: {file_type}"

    if len(waiting) == len(tables) and waiting <= loaded:
        mark_loaded(source, content_hash, sorted(waiting))
    # 시트 하나가 실패해도 먼저 처리한 시트는 적재되므로 반환값이 아니라 상태로 판단
    if get_table_load_status(table_name) != "loaded":
        return f"'{table_name}' 테이블을 적재하지 못했습니다. 원본 파일을 확인해 주세요."
    return None


def ensure_loaded(sql: str):
    """SQL이 참조하는 테이블 중 아직 적재하지 않은 것을 적재. 적재할 수 없으면 TableNotReady."""
    names = referenced_tables(sql)
    if not names:
        return
    try:
        rows = execute_query(
            "SELECT table_name, load_status FROM catalog_tables "
            "WHERE table_name = ANY(%s) AND load_status = ANY(%s)",
            (names, list(NOT_LOADED)),
        )
    except Exception as e:
        # DB 문제라면 이어지는 SQL 실행에서 정확한 오류가 나므로 여기서는 막지 않음
        logger.warning(f"Skipping on-demand load check: {e}")
        return
    for row in rows:
        _ensure_table(row["table_name"], row["load_status"])


def _ensure_table(table_name: str, status: str):
    from agent._audit import log_action

    if status == "failed":
        raise TableNotReady(
            f"'{table_name}' 테이블은 이전 적재에 실패한 상태입니다. "
            "데이터 관리 화면에서 원본 파일을 확인한 뒤 재시도해 주세요."
        )
    result = load_table(table_name)
    log_action(
        action_type="on_demand_load",
        query_text=f"자동 적재: {table_name}",
        result_summary=result["message"],
        status="success" if result["success"] else "failed",
    )
    if not result["success"]:
        raise TableNotReady(result["message"])
