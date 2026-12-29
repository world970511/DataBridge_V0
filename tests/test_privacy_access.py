"""
개인정보 보호 통합 테스트.

실제 PostgreSQL에서 AI 조회 계정으로 원본에 접근할 수 없는지와 열람 승인 절차를 확인합니다.
실행: pytest tests/test_privacy_access.py -m integration
"""

from unittest.mock import patch

import pandas as pd
import pytest

pytestmark = pytest.mark.integration

TABLE = "test_고객"
SALES = "test_sales"
SECRETS = ("김민수", "이서연", "010-1234-5678", "1234-5678")


@pytest.fixture(scope="module", autouse=True)
def database():
    from db.connection import check_connection
    if not check_connection():
        pytest.skip("PostgreSQL 필요")
    from db.runtime_schema import ensure_runtime_schema
    ensure_runtime_schema()


@pytest.fixture(autouse=True)
def tables(tmp_path):
    from auth.user_manager import create_user
    from db.connection import execute_command

    def clean():
        from catalog.catalog import remove_table
        for name in (TABLE, SALES, "test_copy", "mart_test", "test_renamed"):
            execute_command(f'DROP TABLE IF EXISTS "{name}" CASCADE')
            remove_table(name)
        execute_command("DELETE FROM pii_access_grants WHERE username LIKE 'test\\_%%'", ())
        execute_command("DELETE FROM approval_requests WHERE requested_by LIKE 'test\\_%%'", ())
        execute_command("DELETE FROM audit_log WHERE user_id LIKE 'test\\_%%'", ())
        execute_command("DELETE FROM users WHERE username LIKE 'test\\_%%'", ())

    clean()
    create_user("test_admin", "pw-for-test", "admin")
    create_user("test_user", "pw-for-test", "user")
    with patch("watcher.metadata_generator._ensure_enrich_worker"), \
            patch("notifications.dispatcher.emit_event"):
        _load(tmp_path, TABLE, {
            "고객명": ["김민수", "이서연", "김민수"],
            "휴대폰": ["010-1234-5678", "010-2222-3333", "01012345678"],
            "지역": ["서울", "부산", "서울"],
            "금액": [1000, 2000, 3000],
        })
        _load(tmp_path, SALES, {"product": ["A", "B"], "amount": [10, 20]})
        yield
    clean()


def _load(tmp_path, name, data):
    from watcher.loader.csv_loader import load_csv
    path = tmp_path / f"{name}.csv"
    pd.DataFrame(data).to_csv(path, index=False)
    assert load_csv(str(path)) == name


def _select(sql):
    from agent.tools.query_db import execute_select
    return execute_select(sql)


def _assert_no_secret(value):
    assert not [s for s in SECRETS if s in str(value)], value


class TestAiQuery:
    def test_personal_columns_are_masked(self):
        result = _select(f'SELECT * FROM "{TABLE}"')
        assert result["success"] and result["row_count"] == 3
        _assert_no_secret(result["data"])
        assert result["data"][0]["고객명"].startswith("[이름 ")
        assert result["data"][0]["지역"] == "서울"

    def test_alias_and_functions_stay_masked(self):
        result = _select(f"SELECT 고객명 || '' AS x, right(휴대폰, 30) AS y FROM {TABLE}")
        assert result["success"]
        _assert_no_secret(result["data"])

    def test_aggregates_match_original(self):
        result = _select(f"SELECT 고객명 AS n, SUM(금액) AS s FROM {TABLE} GROUP BY 고객명 ORDER BY s")
        assert [int(row["s"]) for row in result["data"]] == [2000, 4000]
        # 하이픈 유무가 달라도 같은 번호로 집계
        assert _select(f"SELECT COUNT(DISTINCT 휴대폰) AS c FROM {TABLE}")["data"][0]["c"] == 2

    def test_plain_table_is_unchanged(self):
        assert int(_select(f"SELECT SUM(amount) AS s FROM {SALES}")["data"][0]["s"]) == 30

    @pytest.mark.parametrize("sql", [
        f"SELECT * FROM public.{TABLE}",
        f'SELECT * FROM "public"."{TABLE}"',
        "SELECT username, password_hash FROM users",
        "SELECT secret FROM privacy_key",
        "SELECT * FROM audit_log",
        "SELECT * FROM catalog_tables",
        f"SELECT * INTO test_copy FROM {TABLE}",
        f"SELECT query_to_xml('SELECT * FROM public.{TABLE}', true, true, '')",
        f"SELECT set_config('role', 'admin', false), query_to_xml('SELECT * FROM public.{TABLE}', true, true, '')",
        "SELECT pg_read_file('/etc/passwd')",
    ])
    def test_bypass_is_denied(self, sql):
        result = _select(sql)
        assert result["success"] is False
        _assert_no_secret(result)

    def test_unregistered_table_is_denied(self):
        """기능이 추가되며 생기는 새 시스템 테이블은 목록에 넣지 않아도 차단됩니다."""
        from db.connection import execute_command
        execute_command("CREATE TABLE test_copy AS SELECT 1 AS a")
        assert _select("SELECT * FROM test_copy")["success"] is False


class TestAutoWrite:
    def _run(self, sql):
        from agent.tools.query_db import execute_auto_write
        return execute_auto_write(sql)

    def test_insert_into_plain_table(self):
        assert self._run(f"INSERT INTO {SALES} VALUES ('C', 5)")["success"]
        assert int(_select(f"SELECT SUM(amount) AS s FROM {SALES}")["data"][0]["s"]) == 35

    @pytest.mark.parametrize("sql", [
        f"CREATE TABLE test_copy AS SELECT 고객명 AS a FROM {TABLE}",
        f"INSERT INTO {SALES} SELECT 고객명, 1 FROM {TABLE}",
        "INSERT INTO users (username, password_hash, salt, role) VALUES ('test_x', 'x', 'x', 'admin')",
        "INSERT INTO pii_access_grants (username, table_name, reason, granted_by, expires_at) "
        f"VALUES ('test_user', '{TABLE}', 'r', 'x', now() + interval '1 day')",
        "CREATE FUNCTION test_f() RETURNS int LANGUAGE sql AS 'SELECT 1'",
    ])
    def test_sensitive_write_needs_approval(self, sql):
        result = self._run(sql)
        assert result["success"] is False and result["needs_approval"] is True

    def test_inserted_personal_data_becomes_masked(self):
        assert self._run(f"INSERT INTO {SALES} VALUES ('문의 010-1234-5678', 1)")["success"]
        result = _select(f"SELECT product FROM {SALES}")
        assert result["success"]
        _assert_no_secret(result["data"])


class TestMart:
    def test_mart_never_contains_original(self):
        from agent.tools.create_mart import _execute_mart_sql, _inspect_mart_table
        from catalog.catalog import register_table
        from db.connection import execute_query

        sql = f"CREATE TABLE mart_test AS SELECT 고객명 AS c1, SUM(금액) AS total FROM {TABLE} GROUP BY 고객명"
        result = _execute_mart_sql(sql, "mart_test")
        assert result["success"], result["error"]
        rows, count, columns = _inspect_mart_table("mart_test")
        assert (rows, count) == (2, 2)
        register_table("mart_test", "mart:test", "mart", rows, count, columns)

        _assert_no_secret(execute_query("SELECT * FROM public.mart_test"))
        assert _select("SELECT SUM(total) AS s FROM mart_test")["success"]

        assert _execute_mart_sql(sql, "mart_test")["success"] is False
        assert _execute_mart_sql(sql.replace("TABLE", "TABLE IF NOT EXISTS", 1), "mart_test")["success"]

    def test_mart_cannot_read_original(self):
        from agent.tools.create_mart import _execute_mart_sql
        sql = f"CREATE TABLE mart_test AS SELECT * FROM public.{TABLE}"
        assert _execute_mart_sql(sql, "mart_test")["success"] is False


class TestAccess:
    REASON = "환불 처리를 위한 연락처 확인"

    def _approved(self, hours=1):
        from privacy.access import approve_access, request_access
        request_id = request_access("test_user", TABLE, self.REASON)
        approve_access(request_id, "test_admin", hours)
        return request_id

    def _denied(self, username="test_user", table=TABLE, **kwargs):
        from privacy.access import AccessDenied, view_original
        with pytest.raises(AccessDenied):
            view_original(username, table, **kwargs)

    def test_user_needs_approval(self):
        self._denied()

    def test_approved_user_sees_original_and_is_logged(self):
        from db.connection import execute_query
        from privacy.access import view_original

        self._approved()
        rows = view_original("test_user", TABLE, search="이서연")
        assert [row["휴대폰"] for row in rows] == ["010-2222-3333"]
        logs = execute_query(
            "SELECT metadata FROM audit_log WHERE user_id = 'test_user' AND action_type = 'pii_view'"
        )
        assert len(logs) == 1
        assert logs[0]["metadata"]["table"] == TABLE
        assert logs[0]["metadata"]["reason"] == self.REASON

    def test_approval_does_not_unmask_ai(self):
        self._approved()
        _assert_no_secret(_select(f"SELECT * FROM {TABLE}")["data"])

    def test_approval_covers_only_that_user_and_table(self):
        from auth.user_manager import create_user
        create_user("test_other", "pw-for-test", "user")
        self._approved()
        self._denied("test_other")
        self._denied(table=SALES)
        self._denied(table="users")

    def test_expired_revoked_and_inactive(self):
        from db.connection import execute_command
        from privacy.access import list_active_grants, revoke_access, view_original

        self._approved()
        execute_command("UPDATE pii_access_grants SET expires_at = NOW() WHERE username = 'test_user'")
        self._denied()

        self._approved()
        assert view_original("test_user", TABLE)
        revoke_access(list_active_grants("test_user")[0]["id"], "test_admin")
        self._denied()

        self._approved()
        execute_command("UPDATE users SET is_active = FALSE WHERE username = 'test_user'")
        self._denied()

    def test_only_admin_can_approve(self):
        from privacy.access import AccessDenied, approve_access, request_access
        request_id = request_access("test_user", TABLE, self.REASON)
        with pytest.raises(AccessDenied):
            approve_access(request_id, "test_user", 1)
        self._denied()

    def test_request_cannot_be_approved_twice(self):
        from privacy.access import approve_access
        request_id = self._approved()
        with pytest.raises(ValueError):
            approve_access(request_id, "test_admin", 1)

    def test_reason_required(self):
        from privacy.access import request_access, view_original
        with pytest.raises(ValueError):
            request_access("test_user", TABLE, " ")
        with pytest.raises(ValueError):
            view_original("test_admin", TABLE)
        assert len(view_original("test_admin", TABLE, reason=self.REASON)) == 3

    def test_no_data_without_audit_log(self):
        from privacy import access
        with patch.object(access, "write_audit", side_effect=RuntimeError("log failed")):
            with pytest.raises(RuntimeError):
                access.view_original("test_admin", TABLE, reason=self.REASON)

    def test_grant_ends_when_table_is_deleted(self, tmp_path):
        from catalog.catalog import remove_table
        from db.connection import execute_command
        self._approved()
        execute_command(f'DROP TABLE "{TABLE}"')
        remove_table(TABLE)
        _load(tmp_path, TABLE, {"고객명": ["박지훈"], "금액": [1]})
        self._denied()


class TestSync:
    def test_admin_can_change_columns_and_it_survives_reload(self, tmp_path):
        from privacy.access import AccessDenied
        from privacy.store import set_column_kind

        with pytest.raises(AccessDenied):
            set_column_kind(TABLE, "고객명", "none", "test_user")
        set_column_kind(TABLE, "지역", "address", "test_admin")
        set_column_kind(TABLE, "고객명", "none", "test_admin")
        for _ in range(2):
            row = _select(f"SELECT * FROM {TABLE}")["data"][0]
            assert row["고객명"] == "김민수" and row["지역"].startswith("[주소 ")
            _load(tmp_path, TABLE, {"고객명": ["김민수"], "지역": ["서울"]})

    def test_failed_sync_blocks_access(self):
        from privacy import store
        with patch.object(store, "detect_column", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError):
                store.sync_table(SALES)
        assert _select(f"SELECT * FROM {SALES}")["success"] is False
        store.sync_all()
        assert _select(f"SELECT * FROM {SALES}")["success"] is True

    def test_approved_update_refreshes_copy(self):
        from approval.approval_manager import approve_request, create_request, execute_approved
        request_id = create_request(f"UPDATE {TABLE} SET 지역 = '대전'", "t", "test_user")
        approve_request(request_id, "test_admin")
        assert execute_approved(request_id)["success"]
        assert {r["지역"] for r in _select(f"SELECT 지역 FROM {TABLE}")["data"]} == {"대전"}

    def test_file_named_like_system_table_is_rejected(self, tmp_path):
        from db.connection import execute_query
        from watcher.loader.csv_loader import load_csv
        path = tmp_path / "users.csv"
        path.write_text("a,b\n1,2\n")
        assert load_csv(str(path)) is None
        assert execute_query("SELECT 1 FROM users WHERE username = 'test_admin'")

    def test_system_table_list_is_complete(self):
        import re
        from pathlib import Path
        from db import runtime_schema
        from privacy import store
        ddl = Path("db/init.sql").read_text(encoding="utf-8") + runtime_schema._DDL + store._DDL
        ddl = re.sub(r"^\s*--.*$", "", ddl, flags=re.MULTILINE)
        assert set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", ddl)) == store.SYSTEM_TABLES


class TestPersonalDataMoves:
    """배치와 승인된 SQL이 개인정보를 다른 컬럼으로 옮겨도 AI에는 가린 값만 보입니다."""

    MART = f"CREATE TABLE mart_test AS SELECT 고객명 AS c1, 지역, SUM(금액) AS total FROM {TABLE} GROUP BY 고객명, 지역"

    def _register(self, name):
        from agent.tools.create_mart import _inspect_mart_table
        from catalog.catalog import register_table
        rows, count, columns = _inspect_mart_table(name)
        register_table(name, f"mart:{name}", "mart", rows, count, columns)

    def _run_batch(self, sql):
        from db.connection import execute_command, execute_query
        from jobs.executor import execute_job
        job_id = execute_query(
            "INSERT INTO batch_jobs (job_name, sql_text, cron_expr) VALUES ('test_job', %s, '0 7 * * *') "
            "RETURNING id", (sql,),
        )[0]["id"]
        try:
            result = execute_job(job_id)
        finally:
            execute_command("DELETE FROM batch_job_history WHERE job_id = %s", (job_id,))
            execute_command("DELETE FROM batch_jobs WHERE id = %s", (job_id,))
        assert result["success"], result["message"]

    def _run_approved(self, sql):
        from approval.approval_manager import approve_request, create_request, execute_approved
        request_id = create_request(sql, "t", "test_user")
        approve_request(request_id, "test_admin")
        result = execute_approved(request_id)
        assert result["success"], result["message"]

    def test_batch_refresh_keeps_mart_masked(self):
        from agent.tools.create_mart import _execute_mart_sql
        assert _execute_mart_sql(self.MART, "mart_test")["success"]
        self._register("mart_test")
        query = "SELECT c1, 지역, total FROM mart_test ORDER BY c1"
        before = _select(query)["data"]

        for _ in range(2):
            self._run_batch(f"DROP TABLE IF EXISTS mart_test; {self.MART}")
            # 가린 데이터로 만든 마트와 표식과 집계까지 같음
            assert _select(query)["data"] == before

    def test_new_batch_mart_is_masked_when_registered(self):
        self._run_batch(self.MART)
        assert _select("SELECT * FROM mart_test")["success"] is False
        self._register("mart_test")
        rows = _select("SELECT * FROM mart_test")["data"]
        assert len(rows) == 2
        _assert_no_secret(rows)

    def test_batch_reads_original_values(self):
        """조건은 원본 값으로 비교하므로 기존 배치의 집계 결과가 달라지지 않습니다."""
        self._run_batch(
            f"CREATE TABLE mart_test AS SELECT 지역, COUNT(*) AS n FROM {TABLE} "
            "WHERE 고객명 = '김민수' GROUP BY 지역"
        )
        self._register("mart_test")
        assert _select("SELECT * FROM mart_test")["data"] == [{"지역": "서울", "n": 2}]

    @pytest.mark.parametrize("sql", [
        f"INSERT INTO {SALES} SELECT 고객명, 금액 FROM {TABLE}",
        f"UPDATE {SALES} SET product = (SELECT 고객명 || '님' FROM {TABLE} LIMIT 1)",
        f"DO $$ BEGIN INSERT INTO {SALES} SELECT 고객명, 1 FROM {TABLE}; END $$",
    ])
    def test_approved_write_masks_receiving_column(self, sql):
        self._run_approved(sql)
        result = _select(f"SELECT * FROM {SALES}")
        assert result["success"]
        _assert_no_secret(result["data"])

    def test_renamed_column_stays_masked(self):
        self._run_approved(f"ALTER TABLE {TABLE} RENAME COLUMN 고객명 TO c1")
        result = _select(f"SELECT c1, 지역 FROM {TABLE}")
        assert result["success"]
        _assert_no_secret(result["data"])

    def test_view_does_not_hide_origin(self):
        self._run_approved(f"CREATE VIEW test_view AS SELECT 고객명 AS who FROM {TABLE}")
        try:
            self._run_batch("CREATE TABLE mart_test AS SELECT who AS c1 FROM test_view")
            self._register("mart_test")
            _assert_no_secret(_select("SELECT * FROM mart_test")["data"])
        finally:
            self._run_approved("DROP VIEW test_view")

    def test_function_does_not_hide_origin(self):
        self._run_approved(
            f"CREATE FUNCTION test_lookup() RETURNS text LANGUAGE sql AS 'SELECT max(고객명) FROM {TABLE}'"
        )
        try:
            self._run_batch(f"INSERT INTO {SALES} SELECT test_lookup(), 1")
            _assert_no_secret(_select(f"SELECT * FROM {SALES}")["data"])
        finally:
            self._run_approved("DROP FUNCTION test_lookup")

    def test_intermediate_table_does_not_hide_origin(self):
        """등록하지 않은 중간 테이블을 거쳐 따로 실행해도 추적합니다."""
        self._run_batch(f"CREATE TABLE test_copy AS SELECT 고객명 AS a FROM {TABLE}")
        self._run_batch("CREATE TABLE mart_test AS SELECT a AS c1 FROM test_copy")
        self._register("mart_test")
        _assert_no_secret(_select("SELECT * FROM mart_test")["data"])

    def test_admin_can_unmask_receiving_column(self):
        from privacy.store import set_column_kind
        insert = f"INSERT INTO {SALES} SELECT 지역 || left(고객명, 1), 1 FROM {TABLE}"
        self._run_approved(insert)
        assert _select(f"SELECT product FROM {SALES}")["data"][0]["product"].startswith("[이름 ")
        set_column_kind(SALES, "product", "none", "test_admin")
        self._run_approved(insert)
        products = {row["product"] for row in _select(f"SELECT product FROM {SALES}")["data"]}
        assert products == {"A", "B", "서울김", "부산이"}

    def test_failed_sql_changes_nothing(self):
        from privacy.store import get_pii_columns, run_admin_sql
        with pytest.raises(Exception):
            run_admin_sql(f"INSERT INTO {SALES} SELECT 고객명, 금액 FROM {TABLE}; SELECT 1/0")
        assert get_pii_columns(SALES) == {}
        assert _select(f"SELECT * FROM {SALES}")["data"] == [
            {"product": "A", "amount": 10}, {"product": "B", "amount": 20}]


class TestChatTable:
    def test_created_table_can_be_queried(self):
        from agent.tools.query_db import execute_auto_write
        assert execute_auto_write("CREATE TABLE test_copy (memo text)")["success"]
        assert execute_auto_write("INSERT INTO test_copy VALUES ('안녕'), ('문의 010-1234-5678')")["success"]
        rows = _select("SELECT memo FROM test_copy ORDER BY memo DESC")["data"]
        assert [row["memo"] for row in rows] == ["안녕", "문의 [전화번호]"]
