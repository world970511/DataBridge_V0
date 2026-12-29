"""
가린 사본과 DB 계정 권한을 관리하는 모듈.

AI가 만든 SQL은 관리자 계정이 아니라 권한이 제한된 두 계정으로 실행합니다.
SQL 문자열 검사를 우회하더라도 PostgreSQL이 원본 접근을 거부합니다.

    databridge_reader : 조회와 마트 생성. 개인정보가 없는 테이블은 원본을, 있는 테이블은
                        masked 스키마의 가린 사본만 조회 가능
    databridge_writer : 승인 없이 실행하는 INSERT/CREATE. 개인정보가 없는 테이블만 접근 가능

권한은 카탈로그에 등록되고 sync_table()이 검사를 마친 테이블에만 부여합니다. 시스템 테이블,
등록하지 않은 테이블, 방금 다시 만들어진 테이블은 별도 차단 없이도 조회할 수 없습니다.

배치와 승인된 SQL은 원본을 다루므로 관리자 계정으로 실행합니다(run_admin_sql). 개인정보가 다른
컬럼으로 옮겨 가면 그 컬럼도 가리며, 실행과 가림 처리를 한 트랜잭션으로 묶습니다.
"""

import hashlib
import hmac
import logging
import re
import secrets
from contextlib import contextmanager
from typing import Optional

import psycopg2
from psycopg2.extras import RealDictCursor, execute_values

from config.settings import get_settings
from db.connection import execute_query, get_connection, get_cursor
from privacy.detector import KINDS, detect_column, mask_value
from privacy.lineage import DERIVED, Lineage, LineageError, analyze

logger = logging.getLogger(__name__)

READER = "databridge_reader"
WRITER = "databridge_writer"

# DataBridge 자체가 사용하는 테이블. 같은 이름의 파일이 덮어쓰거나 카탈로그에 등록되지 않게 막습니다.
SYSTEM_TABLES = frozenset({
    "users", "catalog_tables", "catalog_documents", "document_chunks", "catalog_images",
    "audit_log", "batch_jobs", "batch_job_history", "approval_requests", "file_process_log",
    "llm_settings", "notification_subscriptions", "notification_log",
    "file_load_state", "scheduler_state", "chat_sessions", "chat_messages",
    "pii_columns", "pii_access_grants", "privacy_key",
})

_DDL = f"""
CREATE SCHEMA IF NOT EXISTS masked;
CREATE SCHEMA IF NOT EXISTS mart_build;

CREATE TABLE IF NOT EXISTS pii_columns (
    table_name   TEXT NOT NULL,
    column_name  TEXT NOT NULL,
    kind         VARCHAR(20) NOT NULL,           -- 개인정보 종류. 'none'은 관리자가 해제한 컬럼
    is_manual    BOOLEAN NOT NULL DEFAULT FALSE, -- 관리자가 지정한 값은 자동 탐지가 바꾸지 않음
    is_inherited BOOLEAN NOT NULL DEFAULT FALSE, -- SQL로 다른 개인정보 컬럼에서 옮겨 온 값
    PRIMARY KEY (table_name, column_name)
);
ALTER TABLE pii_columns ADD COLUMN IF NOT EXISTS is_inherited BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS pii_access_grants (
    id           SERIAL PRIMARY KEY,
    request_id   INTEGER UNIQUE,
    username     VARCHAR(100) NOT NULL,
    table_name   TEXT NOT NULL,
    reason       TEXT NOT NULL,
    granted_by   VARCHAR(100) NOT NULL,
    granted_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    revoked_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_pii_grants_user ON pii_access_grants(username, table_name);

CREATE TABLE IF NOT EXISTS privacy_key (
    id     INTEGER PRIMARY KEY CHECK (id = 1),
    secret TEXT NOT NULL
);

GRANT USAGE ON SCHEMA public TO {READER}, {WRITER};
GRANT USAGE ON SCHEMA masked TO {READER};
GRANT USAGE, CREATE ON SCHEMA mart_build TO {READER};
GRANT CREATE ON SCHEMA public TO {WRITER};
"""


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _role_password(role: str) -> str:
    """관리자 DB 비밀번호에서 유도. 별도 설정 없이 UI와 worker가 같은 값을 얻습니다."""
    return hmac.new(get_settings().db.password.encode(), role.encode(), hashlib.sha256).hexdigest()


def ensure_privacy_schema(cur):
    """계정, 스키마, 테이블을 생성. db/runtime_schema.py가 기동 시 잠금을 잡고 호출합니다."""
    for role in (READER, WRITER):
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
        action = "ALTER" if cur.fetchone() else "CREATE"
        cur.execute(
            f"{action} ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT "
            "PASSWORD %s",
            (_role_password(role),),
        )
    cur.execute(_DDL)
    cur.execute(
        "INSERT INTO privacy_key (id, secret) VALUES (1, %s) ON CONFLICT (id) DO NOTHING",
        (secrets.token_hex(32),),
    )


def get_mask_key() -> bytes:
    """가림 표식을 만드는 키. 관리자 계정만 읽을 수 있습니다."""
    return execute_query("SELECT secret FROM privacy_key WHERE id = 1")[0]["secret"].encode()


def is_system_table(table_name: str) -> bool:
    return table_name.lower() in SYSTEM_TABLES


# ============================================
# 테이블 동기화
# ============================================

def sync_table(table_name: str) -> dict[str, str]:
    """
    테이블을 검사해 가린 사본을 만들고 조회 권한을 부여.

    내용이 바뀔 때마다 호출해야 합니다. 실패하면 기존 권한과 사본을 제거하여
    검사하지 않은 내용이 조회되지 않게 합니다.

    Returns: {컬럼명: 개인정보 종류}. 개인정보가 없거나 테이블이 없으면 빈 딕셔너리.
    """
    if is_system_table(table_name):
        return {}
    try:
        with get_cursor() as cur:
            return _sync(cur, table_name)
    except Exception:
        logger.exception(f"Privacy sync failed, blocking access: {table_name}")
        with get_cursor() as cur:
            _block(cur, table_name)
        raise


def _exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = %s", (table_name,)
    )
    return cur.fetchone() is not None


def _block(cur, table_name: str):
    """사본을 지우고 원본 권한을 회수. AI 계정이 만든 테이블은 소유권도 가져옵니다."""
    cur.execute(f"DROP TABLE IF EXISTS masked.{_quote(table_name)}")
    if _exists(cur, table_name):
        table = f"public.{_quote(table_name)}"
        cur.execute(f"ALTER TABLE {table} OWNER TO CURRENT_USER")
        cur.execute(f"REVOKE ALL ON {table} FROM {READER}, {WRITER}")


def _lock(cur, table_name: str):
    """UI와 worker가 같은 테이블을 동시에 처리하지 않도록 트랜잭션이 끝날 때까지 잠금."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"privacy:{table_name}",))


def _sync(cur, table_name: str) -> dict[str, str]:
    _lock(cur, table_name)
    _block(cur, table_name)
    cur.execute("SELECT to_regclass(%s)", (f"public.{_quote(table_name)}",))
    if cur.fetchone()[0] is None:
        cur.execute(
            "SELECT 1 FROM catalog_tables WHERE table_name = %s AND load_status <> 'loaded'",
            (table_name,),
        )
        if not cur.fetchone():  # 등록만 하고 아직 적재하지 않은 테이블이면 컬럼 정보를 유지
            _forget(cur, table_name)
        return {}
    cur.execute("SELECT 1 FROM catalog_tables WHERE table_name = %s", (table_name,))
    if not cur.fetchone() or not _exists(cur, table_name):
        # 컬럼 정보는 남겨, 이 테이블이나 뷰를 거쳐 개인정보가 옮겨지는 것을 계속 추적
        _revoke_grants(cur, table_name)
        return {}

    table = f"public.{_quote(table_name)}"
    cur.execute(
        """
        SELECT attname, format_type(atttypid, atttypmod)
        FROM pg_attribute
        WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped
        ORDER BY attnum
        """,
        (table,),
    )
    columns = cur.fetchall()
    names = [name for name, _ in columns]
    if not names:
        return {}
    cur.execute(f"SELECT {', '.join(map(_quote, names))} FROM {table}")
    rows = cur.fetchall()

    cur.execute(
        "SELECT column_name, kind FROM pii_columns "
        "WHERE table_name = %s AND (is_manual OR is_inherited)",
        (table_name,),
    )
    fixed = dict(cur.fetchall())
    kinds = {}
    for index, name in enumerate(names):
        kind = fixed.get(name) or detect_column(name, (row[index] for row in rows))
        if kind and kind != "none":
            kinds[name] = kind

    cur.execute(
        "DELETE FROM pii_columns WHERE table_name = %s AND NOT is_manual AND NOT is_inherited",
        (table_name,),
    )
    for name, kind in kinds.items():
        cur.execute(
            "INSERT INTO pii_columns (table_name, column_name, kind) VALUES (%s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (table_name, name, kind),
        )

    if not kinds:
        cur.execute(f"GRANT SELECT ON {table} TO {READER}")
        cur.execute(f"GRANT SELECT, INSERT ON {table} TO {WRITER}")
        return {}

    masked = f"masked.{_quote(table_name)}"
    definitions = ", ".join(
        f"{_quote(name)} {'TEXT' if name in kinds else type_}" for name, type_ in columns
    )
    cur.execute(f"CREATE TABLE {masked} ({definitions})")
    cur.execute("SELECT secret FROM privacy_key WHERE id = 1")
    key = cur.fetchone()[0].encode()
    execute_values(
        cur,
        f"INSERT INTO {masked} VALUES %s",
        [
            tuple(
                mask_value(kinds[name], value, key) if name in kinds else value
                for name, value in zip(names, row)
            )
            for row in rows
        ],
        page_size=1000,
    )
    cur.execute(f"GRANT SELECT ON {masked} TO {READER}")
    # 이 기능 도입 전에 저장된 카탈로그 샘플 값에서도 제거
    cur.execute(
        "UPDATE catalog_tables SET sample_values = sample_values - %s::text[] "
        "WHERE table_name = %s AND sample_values IS NOT NULL",
        (list(kinds), table_name),
    )
    logger.info(f"Masked copy created: {table_name} ({', '.join(kinds)})")
    return kinds


def record_pending_columns(table_name: str, df):
    """
    아직 적재하지 않은 파일의 개인정보 컬럼을 기록.

    AI가 첫 질문의 SQL을 만들 때부터 가려진 컬럼을 알 수 있게 합니다. 적재할 때 다시 검사합니다.
    """
    kinds = {
        str(name): detect_column(name, df.iloc[:, index].dropna())
        for index, name in enumerate(df.columns)
    }
    with get_cursor() as cur:
        cur.execute(
            "DELETE FROM pii_columns WHERE table_name = %s AND NOT is_manual", (table_name,)
        )
        for name, kind in kinds.items():
            if kind:
                cur.execute(
                    "INSERT INTO pii_columns (table_name, column_name, kind) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (table_name, name, kind),
                )


def _forget(cur, table_name: str):
    """삭제된 테이블의 기록 정리. 나중에 같은 이름의 테이블이 생겨도 열람 승인이 이어지지 않습니다."""
    cur.execute("DELETE FROM pii_columns WHERE table_name = %s", (table_name,))
    _revoke_grants(cur, table_name)


def _revoke_grants(cur, table_name: str):
    cur.execute(
        "UPDATE pii_access_grants SET revoked_at = NOW() "
        "WHERE table_name = %s AND revoked_at IS NULL",
        (table_name,),
    )


def _known_tables() -> list[str]:
    rows = execute_query(
        """
        SELECT table_name AS name FROM catalog_tables
        UNION SELECT tablename FROM pg_tables WHERE schemaname = 'masked'
        UNION SELECT table_name FROM pii_columns
        """
    )
    return sorted(row["name"] for row in rows)


def _sync_each(names: list[str]):
    for name in names:
        try:
            sync_table(name)
        except Exception:
            continue  # 해당 테이블만 차단된 상태로 두고 계속 진행 (sync_table이 로그 기록)


def sync_all():
    """등록된 모든 테이블을 동기화. worker 기동 시 호출하여 기존 배포의 데이터에도 적용합니다."""
    _sync_each(_known_tables())


# ============================================
# 관리자 계정으로 SQL 실행
# ============================================

def run_admin_sql(sql: str, timeout_ms: Optional[int] = None) -> int:
    """
    배치와 승인된 SQL을 원본 권한으로 실행하고, 바뀐 테이블을 가림 처리.

    개인정보가 다른 테이블이나 컬럼으로 옮겨 가면 받은 컬럼도 가림 대상이 됩니다.
    모든 과정이 한 트랜잭션이므로 가리기 전의 내용이 AI에 보이는 순간이 없습니다.

    Returns: 영향받은 행 수.
    """
    from watcher.loader.on_demand_loader import ensure_loaded

    ensure_loaded(sql)
    with get_cursor() as cur:
        pii = _load_pii(cur)
        lineage = _analyze(cur, sql, pii)
        before = _column_positions(cur, pii)
        # 파일 적재와 같은 순서(동기화 잠금 → 테이블 잠금)로 잠가 교착 상태를 피함
        for name in sorted(lineage.targets if lineage else ()):
            _lock(cur, name)

        if timeout_ms:
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        cur.execute(sql)
        affected = max(cur.rowcount, 0)
        # SQL이 세션 설정을 바꿨더라도 이후 처리에 영향이 없도록 복원
        cur.execute("SET LOCAL search_path TO DEFAULT")

        changed = _written_tables(cur)
        if lineage:
            changed |= lineage.targets
            _inherit(cur, lineage)
        else:
            _mask_unknown(cur, sql, pii, changed)
            changed |= {name for name in _catalog_names(cur) if name.lower() in sql.lower()}
        _follow_renames(cur, pii, before)

        for name in sorted(changed):
            if is_system_table(name):
                continue
            cur.execute("SAVEPOINT privacy_sync")
            try:
                _sync(cur, name)
            except Exception:
                logger.exception(f"Privacy sync failed, blocking access: {name}")
                cur.execute("ROLLBACK TO SAVEPOINT privacy_sync")
                _block(cur, name)
            cur.execute("RELEASE SAVEPOINT privacy_sync")
    return affected


def _load_pii(cur) -> dict[str, dict[str, str]]:
    cur.execute("SELECT table_name, column_name, kind FROM pii_columns WHERE kind <> 'none'")
    result: dict[str, dict[str, str]] = {}
    for table, column, kind in cur.fetchall():
        result.setdefault(table, {})[column] = kind
    return result


def _catalog_names(cur) -> list[str]:
    cur.execute("SELECT table_name FROM catalog_tables")
    return [row[0] for row in cur.fetchall()]


def _analyze(cur, sql: str, pii: dict) -> Optional[Lineage]:
    """SQL의 컬럼 계보를 분석. 해석할 수 없으면 None."""
    cur.execute(
        """
        SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum)
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm')
          AND a.attnum > 0 AND NOT a.attisdropped
        GROUP BY c.relname
        """
    )
    schema = dict(cur.fetchall())
    cur.execute(
        "SELECT viewname, definition FROM pg_views WHERE schemaname = 'public' "
        "UNION ALL SELECT matviewname, definition FROM pg_matviews WHERE schemaname = 'public'"
    )
    views = dict(cur.fetchall())
    try:
        return analyze(sql, schema, pii, views, _user_functions(cur))
    except LineageError as e:
        logger.warning(f"Could not trace columns, masking conservatively: {e}")
        return None


def _user_functions(cur) -> list[str]:
    cur.execute(
        """
        SELECT DISTINCT p.proname FROM pg_proc p
        WHERE p.pronamespace = 'public'::regnamespace
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
        """
    )
    return [row[0] for row in cur.fetchall()]


def _written_tables(cur) -> set[str]:
    """현재 트랜잭션에서 행이 추가되거나 바뀐 public 테이블. 함수 안에서 바꾼 것도 포함됩니다."""
    cur.execute(
        "SELECT relname FROM pg_stat_xact_user_tables "
        "WHERE schemaname = 'public' AND n_tup_ins + n_tup_upd + n_tup_del > 0"
    )
    return {row[0] for row in cur.fetchall()}


def _add_inherited(cur, table_name: str, kinds: dict[str, str]):
    """이어받은 종류를 기록. 관리자가 지정한 컬럼은 바꾸지 않습니다."""
    cur.execute("SELECT to_regclass(%s)", (f"public.{_quote(table_name)}",))
    if cur.fetchone()[0] is None or is_system_table(table_name):
        return
    for column, kind in kinds.items():
        cur.execute(
            """
            INSERT INTO pii_columns (table_name, column_name, kind, is_inherited)
            VALUES (%s, %s, %s, TRUE)
            ON CONFLICT (table_name, column_name)
            DO UPDATE SET kind = EXCLUDED.kind, is_inherited = TRUE
            WHERE NOT pii_columns.is_manual
            """,
            (table_name, column, kind),
        )


def _inherit(cur, lineage: Lineage):
    for name in lineage.created:
        cur.execute(
            "DELETE FROM pii_columns WHERE table_name = %s AND NOT is_manual", (name,)
        )
    for name, kinds in lineage.kinds.items():
        _add_inherited(cur, name, kinds)


def _mask_unknown(cur, sql: str, pii: dict, written: set[str]):
    """
    해석할 수 없는 SQL이 개인정보 테이블이나 사용자 정의 함수를 언급하면 값이 바뀐 테이블의
    문자 컬럼을 모두 가림.

    잘못 가린 컬럼은 관리자가 해제할 수 있습니다.
    """
    lowered = sql.lower()
    if not pii or not any(name.lower() in lowered for name in [*pii, *_user_functions(cur)]):
        return
    for name in written:
        cur.execute(
            """
            SELECT a.attname FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
            WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped
              AND t.typcategory NOT IN ('N', 'B', 'D', 'T')
            """,
            (f"public.{_quote(name)}",),
        )
        known = pii.get(name, {})
        _add_inherited(cur, name, {c: DERIVED for (c,) in cur.fetchall() if c not in known})


def _column_positions(cur, pii: dict) -> list[tuple]:
    """개인정보 컬럼의 [(테이블 OID, 컬럼 번호, 테이블명, 컬럼명), ...]."""
    if not pii:
        return []
    cur.execute(
        """
        SELECT a.attrelid, a.attnum, c.relname, a.attname
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(%s)
          AND a.attnum > 0 AND NOT a.attisdropped
        """,
        (list(pii),),
    )
    return [row for row in cur.fetchall() if row[3] in pii[row[2]]]


def _follow_renames(cur, pii: dict, before: list[tuple]):
    """이름이 바뀐 테이블과 컬럼에 기존 종류를 이어 줌."""
    if not before:
        return
    cur.execute(
        """
        SELECT a.attrelid, a.attnum, c.relname, a.attname
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        WHERE a.attrelid = ANY(%s::oid[]) AND a.attnum > 0 AND NOT a.attisdropped
        """,
        (list({row[0] for row in before}),),
    )
    after = {(oid, number): (table, column) for oid, number, table, column in cur.fetchall()}
    for oid, number, table, column in before:
        current = after.get((oid, number))
        if current and current != (table, column):
            _add_inherited(cur, current[0], {current[1]: pii[table][column]})


# ============================================
# 개인정보 컬럼 정보
# ============================================

def get_pii_columns(table_name: Optional[str] = None) -> dict[str, dict[str, str]]:
    """가림 대상 컬럼을 {테이블명: {컬럼명: 종류}}로 반환."""
    sql = "SELECT table_name, column_name, kind FROM pii_columns WHERE kind <> 'none'"
    rows = execute_query(sql + " AND table_name = %s", (table_name,)) if table_name \
        else execute_query(sql)
    result: dict[str, dict[str, str]] = {}
    for row in rows:
        result.setdefault(row["table_name"], {})[row["column_name"]] = row["kind"]
    return result


def set_column_kind(table_name: str, column_name: str, kind: Optional[str], admin: str):
    """
    관리자가 컬럼의 개인정보 종류를 지정. 'none'은 가림 해제, None은 자동 탐지로 되돌림.

    변경과 감사 기록을 한 트랜잭션으로 처리합니다.
    """
    from privacy.access import require_admin, write_audit

    if kind is not None and kind != "none" and kind not in KINDS:
        raise ValueError(f"알 수 없는 개인정보 종류: {kind}")
    with get_cursor(dict_cursor=True) as cur:
        require_admin(cur, admin)
        if kind is None:
            cur.execute(
                "DELETE FROM pii_columns WHERE table_name = %s AND column_name = %s",
                (table_name, column_name),
            )
        else:
            cur.execute(
                """
                INSERT INTO pii_columns (table_name, column_name, kind, is_manual)
                VALUES (%s, %s, %s, TRUE)
                ON CONFLICT (table_name, column_name)
                DO UPDATE SET kind = EXCLUDED.kind, is_manual = TRUE
                """,
                (table_name, column_name, kind),
            )
        write_audit(cur, "pii_column_change", admin, {
            "table": table_name, "column": column_name, "kind": kind or "auto",
        })
    sync_table(table_name)


# ============================================
# 제한된 계정으로 SQL 실행
# ============================================

@contextmanager
def restricted_cursor(role: str, search_path: str, read_only: bool, timeout_ms: int):
    """제한된 계정으로 접속한 커서. 세션 설정이 남지 않도록 매번 새로 연결합니다."""
    db = get_settings().db
    conn = psycopg2.connect(
        host=db.host, port=db.port, dbname=db.name,
        user=role, password=_role_password(role),
    )
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"SET search_path = {search_path}")
        cur.execute(f"SET statement_timeout = {int(timeout_ms)}")
        if read_only:
            cur.execute("SET TRANSACTION READ ONLY")
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reader_cursor(timeout_ms: int):
    """AI 조회용 커서. 개인정보가 있는 테이블은 이름이 같은 가린 사본으로 연결됩니다."""
    return restricted_cursor(READER, "masked, public", True, timeout_ms)


def writer_execute(sql: str, timeout_ms: int) -> tuple[int, list[str]]:
    """
    승인 없이 실행하는 INSERT/CREATE TABLE. 권한이 없으면 InsufficientPrivilege 예외.

    Returns: (영향받은 행 수, 새로 만든 테이블 목록). 새 테이블은 카탈로그에 등록해야 조회할 수 있습니다.
    """
    with restricted_cursor(WRITER, "public", False, timeout_ms) as cur:
        cur.execute(sql)
        affected = max(cur.rowcount, 0)
        cur.execute(
            "SELECT relname FROM pg_stat_xact_user_tables WHERE schemaname = 'public' AND n_tup_ins > 0"
        )
        written = [row["relname"] for row in cur.fetchall()]
        # 동기화를 마친 테이블은 소유자가 바뀌므로 아직 등록하지 않은 테이블만 나옴
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tableowner = CURRENT_USER"
        )
        created = [row["tablename"] for row in cur.fetchall()]
    _sync_each([name for name in written if name not in created])
    return affected, created


def build_mart(sql: str, mart_name: str, timeout_ms: int) -> int:
    """
    CREATE TABLE ... AS SELECT를 조회 계정으로 실행해 마트를 생성.

    별도 스키마에서 가린 데이터로 만든 뒤 public으로 옮기므로, 컬럼 이름을 바꾸거나
    값을 가공해도 원본 개인정보가 마트에 들어가지 않습니다.
    조회 권한은 카탈로그에 등록할 때 부여됩니다.
    """
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('privacy:mart_build'))")
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'mart_build'")
        leftovers = [row[0] for row in cur.fetchall()]
        for name in leftovers:
            cur.execute(f"DROP TABLE mart_build.{_quote(name)}")
        if leftovers:
            conn.commit()
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('privacy:mart_build'))")

        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            "AND lower(tablename) = lower(%s)", (mart_name,),
        )
        if cur.fetchone():
            if re.match(r"\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\b", sql, re.IGNORECASE):
                return 0
            raise ValueError(f"이미 존재하는 마트입니다: {mart_name}")

        with restricted_cursor(READER, "mart_build, masked, public", False, timeout_ms) as reader:
            reader.execute(sql)
            affected = max(reader.rowcount, 0)

        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'mart_build'")
        for (name,) in cur.fetchall():
            table = f"mart_build.{_quote(name)}"
            cur.execute(f"ALTER TABLE {table} OWNER TO CURRENT_USER")
            cur.execute(f"ALTER TABLE {table} SET SCHEMA public")
        cur.close()
    return affected
