"""
CSV/Excel 파일의 적재 상태(내용 해시)를 관리하는 모듈.

DB 적재는 기존 테이블을 DROP 후 다시 만들기 때문에, 내용이 그대로인 파일을 앱 기동 시마다
다시 적재하면 승인받아 수정한 데이터가 원본 파일 상태로 돌아갑니다. 마지막으로 적재한 파일의
해시를 file_load_state에 저장해 두고, 내용이 바뀐 파일만 다시 적재하도록 합니다.
"""

import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from db.connection import execute_command, execute_query

logger = logging.getLogger(__name__)


def compute_hash(file_path: str) -> Optional[str]:
    """파일 내용의 SHA-256 해시를 반환. 읽을 수 없으면 None."""
    digest = hashlib.sha256()
    try:
        with open(file_path, "rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as e:
        logger.warning(f"Cannot hash file: {file_path} ({e})")
        return None
    return digest.hexdigest()


def is_already_loaded(file_path: str, content_hash: Optional[str]) -> bool:
    """
    같은 내용이 이미 적재되어 있어 다시 적재할 필요가 없는지 확인.

    카탈로그에 해당 테이블이 하나도 없으면(데이터 관리 화면에서 삭제된 경우 등) 다시 적재합니다.
    승인받은 DROP TABLE은 카탈로그에 남아 있으므로 테이블을 되살리지 않습니다.
    상태를 조회할 수 없으면 False를 반환합니다.
    """
    if not content_hash:
        return False

    try:
        rows = execute_query(
            "SELECT content_hash, table_names FROM file_load_state WHERE file_path = %s",
            (str(file_path),),
        )
        if rows:
            if rows[0]["content_hash"] != content_hash:
                return False
            return _any_in_catalog(rows[0]["table_names"])

        tables = _tables_loaded_before_tracking(file_path)
        if not tables or not _any_in_catalog(tables):
            return False
        mark_loaded(file_path, content_hash, tables)
        logger.info(f"Adopted previously loaded file without reloading: {file_path}")
        return True
    except Exception as e:
        logger.warning(f"Failed to check load state: {file_path} ({e})")
        return False


def get_recorded_hash(file_path: str) -> Optional[str]:
    """마지막으로 등록하거나 적재한 내용의 해시. 기록이 없으면 None."""
    rows = execute_query(
        "SELECT content_hash FROM file_load_state WHERE file_path = %s", (str(file_path),)
    )
    return rows[0]["content_hash"] if rows else None


def mark_loaded(file_path: str, content_hash: Optional[str], tables: list[str]):
    """등록하거나 적재한 파일의 해시와 테이블 이름을 기록."""
    if not content_hash or not tables:
        return
    try:
        execute_command(
            """
            INSERT INTO file_load_state (file_path, content_hash, table_names)
            VALUES (%s, %s, %s)
            ON CONFLICT (file_path) DO UPDATE SET
                content_hash = EXCLUDED.content_hash,
                table_names = EXCLUDED.table_names,
                loaded_at = NOW()
            """,
            (str(file_path), content_hash, list(tables)),
        )
    except Exception as e:
        logger.warning(f"Failed to record load state: {file_path} ({e})")


def clear_state(file_path: str):
    """파일이 삭제되거나 더 이상 테이블로 적재되지 않을 때 상태를 제거."""
    try:
        execute_command("DELETE FROM file_load_state WHERE file_path = %s", (str(file_path),))
    except Exception as e:
        logger.warning(f"Failed to clear load state: {file_path} ({e})")


def _any_in_catalog(tables: list[str]) -> bool:
    return bool(execute_query(
        "SELECT 1 FROM catalog_tables WHERE table_name = ANY(%s) LIMIT 1",
        (list(tables),),
    ))


def _tables_loaded_before_tracking(file_path: str) -> list[str]:
    """
    해시 기록이 도입되기 전에 적재된 파일이면 그때 만든 테이블 목록을 반환.

    이 기능을 처음 배포할 때 기존 수정 내용이 한 번 더 초기화되는 것을 막기 위한 것으로,
    마지막 처리가 성공한 DB 적재이고 이후 파일 크기와 수정 시각에 변화가 없는 경우에만 인정합니다.
    """
    rows = execute_query(
        """
        SELECT action, status, file_size, target_table, processed_at
        FROM file_process_log
        WHERE file_path = %s AND action IN ('load_to_db', 'delete')
        ORDER BY id DESC
        LIMIT 1
        """,
        (str(file_path),),
    )
    if not rows:
        return []

    last = rows[0]
    stat = Path(file_path).stat()
    modified_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    unchanged = (
        last["action"] == "load_to_db"
        and last["status"] == "success"
        and last["target_table"]
        and last["file_size"] == stat.st_size
        and modified_at <= last["processed_at"]
    )
    return last["target_table"].split(",") if unchanged else []
