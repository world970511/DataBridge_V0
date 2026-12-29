"""
온디맨드 적재 테스트.

처음 보는 파일은 카탈로그에 등록만 하고, 테이블을 처음 사용할 때 적재하는지 검증합니다.

실행:
    pytest tests/test_on_demand_loader.py -v -m unit
    pytest tests/test_on_demand_loader.py -v -m integration
"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pandas as pd
import pytest

from db.sql_tables import referenced_tables


@pytest.mark.unit
class TestReferencedTables:

    @pytest.mark.parametrize("sql, expected", [
        ('SELECT * FROM public.sales s JOIN "products" p ON s.id = p.id', {"sales", "products"}),
        ("SELECT updated_at FROM x", {"x"}),
        ("SELECT * FROM a, b WHERE a.id IN (SELECT id FROM c)", {"a", "b", "c"}),
        ("WITH recent AS (SELECT * FROM sales) SELECT * FROM recent", {"sales"}),
        ("SELECT EXTRACT(year FROM sold_at) FROM 매출", {"매출"}),
        ("INSERT INTO mart_a SELECT * FROM t1", {"mart_a", "t1"}),
        ("UPDATE sales SET a = 1", {"sales"}),
        ("DELETE FROM sales", {"sales"}),
        ("ALTER TABLE sales ADD COLUMN x INT", {"sales"}),
        ("DROP TABLE IF EXISTS m; CREATE TABLE m AS SELECT * FROM sales", {"m", "sales"}),
        ("SELECT * FROM masked.sales", set()),
        ("이건 SQL이 아님 FROM sales (", {"sales"}),
    ])
    def test_tables(self, sql, expected):
        assert set(referenced_tables(sql)) == expected


def _query(sql, params=None):
    from db.connection import execute_query
    return execute_query(sql, params)


def _exists(name):
    return _query("SELECT to_regclass(%s) AS t", (f"public.{name}",))[0]["t"] is not None


def _status(name):
    from catalog.catalog import get_table_load_status
    return get_table_load_status(name)


@pytest.fixture
def key():
    return f"od_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def env(key, tmp_path):
    """파일을 감시 폴더에 넣는 것과 같은 경로로 처리하고, 끝나면 정리."""
    from catalog.catalog import remove_table
    from db.connection import execute_command
    from watcher.classifier import classify_file

    class Env:
        name = key

        @staticmethod
        def csv(data, name=key):
            path = tmp_path / f"{name}.csv"
            pd.DataFrame(data).to_csv(path, index=False)
            classify_file(str(path))
            return path

        @staticmethod
        def excel(sheets, name=key):
            path = tmp_path / f"{name}.xlsx"
            with pd.ExcelWriter(path) as writer:
                for sheet, data in sheets.items():
                    pd.DataFrame(data).to_excel(writer, sheet_name=sheet, index=False)
            classify_file(str(path))
            return path

    with patch("watcher.metadata_generator._ensure_enrich_worker"), \
            patch("notifications.dispatcher.emit_event"):
        yield Env
    rows = _query("SELECT table_name AS n FROM catalog_tables WHERE table_name LIKE %s "
                  "UNION SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename LIKE %s",
                  (f"%{key}%", f"%{key}%"))
    for row in rows:
        execute_command(f'DROP TABLE IF EXISTS "{row["n"]}" CASCADE')
        remove_table(row["n"])
    execute_command("DELETE FROM file_load_state WHERE file_path LIKE %s", (f"%{key}%",))


NUMBERS = {"id": range(20), "amount": range(0, 2000, 100)}


@pytest.mark.integration
class TestRegister:

    def test_new_file_is_registered_without_table(self, env):
        env.csv(NUMBERS)
        assert _status(env.name) == "pending"
        assert not _exists(env.name)

    def test_unchanged_file_keeps_state(self, env):
        from agent.tools.query_db import execute_select
        env.csv(NUMBERS)
        assert execute_select(f"SELECT * FROM {env.name}")["row_count"] == 20
        env.csv(NUMBERS)  # 앱을 재시작한 경우와 같음
        assert _status(env.name) == "loaded"

    def test_changed_file_in_use_is_reloaded_immediately(self, env):
        """사용 중인 테이블을 대기로 되돌리면 배치가 이전 내용을 읽으므로 바로 다시 적재합니다."""
        from watcher.loader.on_demand_loader import load_table
        env.csv(NUMBERS)
        load_table(env.name)
        env.csv({"id": range(30), "amount": range(30)})
        assert _status(env.name) == "loaded"
        assert _query(f"SELECT COUNT(*) AS n FROM {env.name}")[0]["n"] == 30

    def test_changed_pending_file_is_registered_again(self, env):
        env.csv(NUMBERS)
        env.csv({"id": range(30), "price": range(30)})
        assert _status(env.name) == "pending"
        info = _query("SELECT row_count, columns_json FROM catalog_tables WHERE table_name = %s", (env.name,))[0]
        assert info["row_count"] == 30 and info["columns_json"][1]["name"] == "price"

    def test_deleted_file_is_removed_from_catalog(self, env):
        from watcher.cleanup import cleanup_file
        path = env.csv(NUMBERS)
        path.unlink()
        cleanup_file(str(path), "load_to_db")
        assert _status(env.name) is None

    def test_system_table_name_is_rejected(self, env):
        env.csv(NUMBERS, name="approval_requests")
        assert _status("approval_requests") is None


@pytest.mark.integration
class TestLoadOnUse:
    """SQL을 실행하는 모든 경로가 처음 사용할 때 적재합니다."""

    def _loaded(self, name):
        return _status(name) == "loaded" and _exists(name)

    def test_chat_select(self, env):
        from agent.tools.query_db import execute_select
        env.csv(NUMBERS)
        result = execute_select(f"SELECT SUM(amount) AS total FROM {env.name}")
        assert result["success"], result["error"]
        assert result["data"][0]["total"] == 19000

    def test_chat_insert_is_kept(self, env):
        from agent.tools.query_db import execute_auto_write
        env.csv(NUMBERS)
        assert execute_auto_write(f"INSERT INTO {env.name} VALUES (99, 1)")["success"]
        assert _query(f"SELECT COUNT(*) AS n FROM {env.name}")[0]["n"] == 21

    def test_mart(self, env):
        from agent.tools.create_mart import _execute_mart_sql
        env.csv(NUMBERS)
        mart = f"mart_{env.name}"
        result = _execute_mart_sql(f"CREATE TABLE {mart} AS SELECT SUM(amount) AS total FROM {env.name}", mart)
        assert result["success"], result["error"]
        assert self._loaded(env.name)

    def test_batch_sql(self, env):
        from privacy.store import run_admin_sql
        env.csv(NUMBERS)
        run_admin_sql(f"CREATE TABLE copy_{env.name} AS SELECT * FROM {env.name}")
        assert self._loaded(env.name)

    def test_approved_update_survives_restart(self, env):
        from approval.approval_manager import approve_request, create_request, execute_approved
        env.csv(NUMBERS)
        request = create_request(sql=f"UPDATE {env.name} SET amount = 7", title="t", requested_by="kim")
        assert not _exists(env.name)  # 승인 전에는 적재하지 않음
        approve_request(request, "admin")
        result = execute_approved(request)
        assert result["success"] and result["rows_affected"] == 20
        env.csv(NUMBERS)
        assert _query(f"SELECT DISTINCT amount FROM {env.name}") == [{"amount": 7}]

    def test_concurrent_first_use_loads_once(self, env):
        from agent.tools.query_db import execute_select
        env.csv(NUMBERS)
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: execute_select(f"SELECT * FROM {env.name}"), range(4)))
        assert all(r["success"] and r["row_count"] == 20 for r in results), results
        loads = _query("SELECT COUNT(*) AS n FROM file_process_log WHERE target_table = %s "
                       "AND action = 'load_to_db'", (env.name,))
        assert loads[0]["n"] == 1

    def test_name_is_reserved_before_loading(self, env):
        from jobs.storage import check_writable
        from jobs.tasks.mart_refresh import _check_replaceable
        env.csv(NUMBERS)
        for check in (check_writable, _check_replaceable):
            with pytest.raises(ValueError):
                check(env.name)


@pytest.mark.integration
class TestFailure:

    def test_missing_file_is_reported_and_not_retried(self, env):
        from agent.tools.query_db import execute_select
        path = env.csv(NUMBERS)
        path.unlink()
        assert "원본 파일" in execute_select(f"SELECT * FROM {env.name}")["error"]
        assert _status(env.name) == "failed"
        with patch("watcher.loader.on_demand_loader.load_table") as load:
            assert "재시도" in execute_select(f"SELECT * FROM {env.name}")["error"]
        load.assert_not_called()

    def test_retry_after_file_is_restored(self, env):
        from watcher.loader.on_demand_loader import load_table
        path = env.csv(NUMBERS)
        content = path.read_bytes()
        path.unlink()
        assert not load_table(env.name)["success"]
        path.write_bytes(content)
        assert load_table(env.name)["success"]


@pytest.mark.integration
class TestExcel:

    def test_empty_sheet_does_not_change_table_name(self, env):
        """등록할 때와 적재할 때 테이블 이름이 달라지면 영원히 적재할 수 없습니다."""
        from watcher.loader.on_demand_loader import load_table
        env.excel({"매출": NUMBERS, "빈시트": {}})
        name = f"{env.name}_매출"
        assert _status(name) == "pending"
        assert load_table(name)["success"]

    def test_sheets_are_loaded_together(self, env):
        from watcher.loader.on_demand_loader import load_table
        env.excel({"a": NUMBERS, "b": NUMBERS})
        assert load_table(f"{env.name}_a")["success"]
        assert _status(f"{env.name}_b") == "loaded"

    def test_retry_keeps_edits_in_other_sheets(self, env):
        from catalog.catalog import update_load_status
        from db.connection import execute_command
        from watcher.loader.on_demand_loader import load_table
        env.excel({"a": NUMBERS, "b": NUMBERS})
        load_table(f"{env.name}_a")
        execute_command(f"UPDATE {env.name}_a SET amount = 7")
        update_load_status(f"{env.name}_b", "failed")
        assert load_table(f"{env.name}_b")["success"]
        assert _query(f"SELECT DISTINCT amount FROM {env.name}_a") == [{"amount": 7}]


@pytest.mark.integration
class TestPrivacy:
    PEOPLE = {
        "고객명": ["김민수", "이서연", "박지훈"] * 7,
        "휴대폰": ["010-1234-5678", "010-2222-3333", "010-9999-0000"] * 7,
        "금액": range(21),
    }

    def test_masked_from_the_first_query(self, env):
        from agent.tools.list_tables import get_all_tables_summary
        from agent.tools.query_db import execute_select
        from privacy.store import get_pii_columns, sync_all
        env.csv(self.PEOPLE)
        sync_all()  # worker 재시작
        assert set(get_pii_columns(env.name)[env.name]) == {"고객명", "휴대폰"}
        section = get_all_tables_summary().split(f" {env.name} (")[1].split("###")[0]
        assert "[MASKED]" in section and "김민수" not in section
        data = str(execute_select(f"SELECT * FROM {env.name}")["data"])
        assert "김민수" not in data and "010-1234-5678" not in data

    def test_admin_setting_before_loading_is_kept(self, env):
        from auth.user_manager import create_user, delete_user
        from privacy.store import get_pii_columns, set_column_kind
        from watcher.loader.on_demand_loader import load_table
        env.csv(self.PEOPLE)
        admin = f"{env.name}_admin"
        create_user(admin, "pw-for-test", "admin")
        try:
            set_column_kind(env.name, "고객명", "none", admin)
            load_table(env.name)
            assert set(get_pii_columns(env.name)[env.name]) == {"휴대폰"}
        finally:
            delete_user(admin, hard_delete=True)

    def test_original_can_be_viewed_before_first_query(self, env):
        from auth.user_manager import create_user, delete_user
        from privacy.access import view_original
        env.csv(self.PEOPLE)
        admin = f"{env.name}_admin"
        create_user(admin, "pw-for-test", "admin")
        try:
            rows = view_original(admin, env.name, reason="고객 문의 확인")
            assert "김민수" in str(rows)
        finally:
            delete_user(admin, hard_delete=True)

    def test_description_is_kept_when_loaded(self, env):
        """등록한 뒤 LLM이 보강한 설명을 적재하면서 덮어쓰지 않습니다."""
        from db.connection import execute_command
        from watcher.loader.on_demand_loader import load_table
        env.csv(NUMBERS)
        execute_command("UPDATE catalog_tables SET description = 'LLM 설명' WHERE table_name = %s", (env.name,))
        load_table(env.name)
        info = _query("SELECT description FROM catalog_tables WHERE table_name = %s", (env.name,))[0]
        assert info["description"] == "LLM 설명"
