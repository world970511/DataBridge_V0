"""
CSV/TSV 파일을 pandas로 읽어 PostgreSQL 테이블로 자동 적재하는 모듈.

파일명에서 테이블명을 생성하고, 확장자에 따라 구분자(CSV→쉼표, TSV→탭)를
자동 감지합니다. .txt 파일이 CSV 구조로 감지되어 라우팅된 경우에도
csv.Sniffer로 구분자를 자동 감지합니다.
인코딩은 UTF-8 → CP949 → EUC-KR → Latin-1 순서로 시도하여
한글 파일도 처리 가능합니다. 기존 동명 테이블은 DROP 후 재생성됩니다.
"""

import csv
import io
import logging
import re
from pathlib import Path
from typing import Optional

import pandas as pd

from db.connection import get_connection
from catalog.catalog import register_table
from privacy.store import record_pending_columns
from watcher.loader._utils import (
    build_catalog_entry,
    check_table_name,
    sanitize_table_name,
    log_file_process,
    df_to_pg_types,
)

logger = logging.getLogger(__name__)


def detect_separator(file_path: str) -> str:
    """
    파일 확장자 및 내용 기반으로 CSV/TSV 구분자를 감지.

    .tsv → 탭, .csv → 쉼표, .txt 등 기타 → csv.Sniffer로 자동 감지.
    Sniffer 실패 시 탭/쉼표 빈도 비교로 폴백합니다.

    Returns: 구분자 문자열 (',' 또는 '\\t').
    """
    suffix = Path(file_path).suffix.lower()

    if suffix == ".tsv":
        return "\t"
    if suffix == ".csv":
        return ","

    # .txt 등 기타 확장자: 파일 내용에서 구분자 자동 감지
    try:
        for encoding in ("utf-8", "cp949", "euc-kr", "latin-1"):
            try:
                with open(file_path, "r", encoding=encoding) as f:
                    sample = f.read(8192)
                break
            except UnicodeDecodeError:
                continue
        else:
            return ","

        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t")
            return dialect.delimiter
        except csv.Error:
            # Sniffer 실패 시 빈도 비교
            tab_count = sample.count("\t")
            comma_count = sample.count(",")
            return "\t" if tab_count > comma_count else ","
    except OSError:
        return ","


def _read_table(file_path: str) -> pd.DataFrame:
    """파일을 읽어 컬럼명을 정리. 데이터가 없으면 ValueError."""
    df = _read_csv(file_path, detect_separator(file_path))
    if df.empty:
        raise ValueError("Empty file")
    df.columns = [sanitize_table_name(str(c)) for c in df.columns]
    return df


def _log_failure(file_path: str, action: str, table_name: str, error: Exception):
    logger.exception(f"CSV {action} failed: {file_path}")
    log_file_process(file_path, "csv", action, table_name, "failed", str(error))

    from notifications.dispatcher import emit_event
    emit_event("file.failed", {"file": Path(file_path).name, "error": str(error)[:300]})


def register_csv(file_path: str, data_category: str = "statistics") -> Optional[str]:
    """
    CSV/TSV 파일의 컬럼과 설명만 카탈로그에 등록 (DB 테이블은 만들지 않음).

    실제 테이블은 처음 사용할 때 on_demand_loader가 load_csv()로 만듭니다.

    Returns: 등록된 테이블 이름 또는 실패 시 None.
    """
    table_name = sanitize_table_name(Path(file_path).stem)
    try:
        df = _read_table(file_path)
        register_table(
            **build_catalog_entry(table_name, df, file_path, "csv", data_category),
            load_status="pending",
        )
        record_pending_columns(table_name, df)
        log_file_process(file_path, "csv", "register", table_name, "success")
        logger.info(f"CSV registered (pending): {file_path} → {table_name} ({len(df)} rows)")
        return table_name
    except Exception as e:
        _log_failure(file_path, "register", table_name, e)
        return None


def load_csv(
    file_path: str, data_category: str = "statistics", refresh_metadata: bool = True
) -> Optional[str]:
    """
    CSV/TSV 파일을 pandas DataFrame으로 읽어 PostgreSQL 테이블로 적재.

    처리 흐름: 구분자 감지 → 다중 인코딩 시도로 파일 읽기 → 컬럼명 SQL 안전 변환 →
    테이블 DROP/CREATE → 데이터 INSERT → Rich Catalog 메타데이터 생성 →
    카탈로그 등록 → 처리 이력 기록.
    빈 파일이거나 예외 발생 시 실패 이력을 남기고 None을 반환합니다.

    Args:
        file_path: CSV/TSV 파일 경로.
        data_category: content_analyzer가 결정한 카테고리 (기본 "statistics").
                       스마트 분류기에서 전달됩니다.
        refresh_metadata: False이면 카탈로그의 기존 설명과 태그를 유지.

    Returns: 생성된 테이블 이름 문자열 또는 실패 시 None.
    """
    path = Path(file_path)
    table_name = sanitize_table_name(path.stem)

    try:
        df = _read_table(file_path)
        _create_and_load(table_name, df)
        register_table(**build_catalog_entry(
            table_name, df, file_path, "csv", data_category, refresh_metadata
        ))

        log_file_process(file_path, "csv", "load_to_db", table_name, "success")
        logger.info(f"CSV loaded: {file_path} → {table_name} ({len(df)} rows)")

        from notifications.dispatcher import emit_event
        emit_event("file.loaded", {"table": table_name, "rows": len(df), "columns": len(df.columns), "file": path.name})

        return table_name

    except Exception as e:
        _log_failure(file_path, "load_to_db", table_name, e)
        return None


def _read_csv(file_path: str, sep: str) -> pd.DataFrame:
    """
    여러 인코딩(UTF-8, CP949, EUC-KR, Latin-1)을 순서대로 시도하여 CSV 파일을 읽음.

    한글이 포함된 파일의 경우 UTF-8 실패 시 CP949, EUC-KR 순으로 시도하며,
    모든 인코딩이 실패하면 ValueError를 발생시킵니다.
    Returns: 파일 내용을 담은 pandas DataFrame.
    """
    for encoding in ("utf-8", "cp949", "euc-kr", "latin-1"):
        try:
            return pd.read_csv(file_path, sep=sep, encoding=encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Cannot decode CSV with any supported encoding: {file_path}")


def _create_and_load(table_name: str, df: pd.DataFrame):
    """
    기존 테이블을 DROP 후 DataFrame 스키마에 맞는 새 테이블을 CREATE하고 데이터를 INSERT.

    df_to_pg_types()로 pandas dtype을 PostgreSQL 타입으로 매핑하여 DDL을 생성하고,
    DataFrame의 각 행을 executemany()로 일괄 삽입합니다. NaN 값은 None으로 변환됩니다.
    """
    check_table_name(table_name)
    col_defs = df_to_pg_types(df)

    create_sql = f"""
        DROP TABLE IF EXISTS "{table_name}";
        CREATE TABLE "{table_name}" (
            {', '.join(f'"{c}" {t}' for c, t in col_defs)}
        );
    """

    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(create_sql)

        if not df.empty:
            cols = ', '.join(f'"{c}"' for c, _ in col_defs)
            placeholders = ', '.join(['%s'] * len(col_defs))
            insert_sql = f'INSERT INTO "{table_name}" ({cols}) VALUES ({placeholders})'

            # NaN → None 변환
            rows = [
                tuple(None if pd.isna(v) else v for v in row)
                for row in df.itertuples(index=False, name=None)
            ]

            cur.executemany(insert_sql, rows)

        cur.close()
