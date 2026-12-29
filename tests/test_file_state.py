"""
파일 적재 상태 테스트.

내용이 바뀌지 않은 CSV/Excel을 다시 적재하지 않아 DB에서 수정한 데이터가
보존되는지 테스트합니다.

실행:
    pytest tests/test_file_state.py -v -m unit
"""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from watcher import classifier, file_state


@pytest.fixture
def csv_file(tmp_path):
    path = tmp_path / "sales.csv"
    path.write_text("id,amount\n" + "\n".join(f"{i},{i * 100}" for i in range(20)))
    return str(path)


@pytest.fixture
def fake_db():
    """file_load_state / file_process_log / catalog_tables 조회를 메모리로 대체."""
    db = {"state": {}, "log": [], "catalog": {"sales"}}

    def query(sql, params):
        if "file_load_state" in sql:
            return [db["state"][params[0]]] if params[0] in db["state"] else []
        if "file_process_log" in sql:
            return db["log"]
        return [{"?column?": 1}] if db["catalog"] & set(params[0]) else []

    def command(sql, params):
        if sql.strip().startswith("DELETE"):
            db["state"].pop(params[0], None)
        else:
            db["state"][params[0]] = {"content_hash": params[1], "table_names": params[2]}

    # 테이블이 이미 DB에 있는 파일의 재적재를 검증. 처음 보는 파일은 test_on_demand_loader.py에서 다룸
    with patch.object(file_state, "execute_query", side_effect=query), \
         patch.object(file_state, "execute_command", side_effect=command), \
         patch("watcher.loader.on_demand_loader.source_lock", return_value=nullcontext()), \
         patch("watcher.loader.on_demand_loader.has_table", return_value=True):
        yield db


@pytest.mark.unit
class TestReload:
    """_route_to_db_loader() — 내용이 바뀐 파일만 다시 적재합니다."""

    def test_unchanged_file_is_not_reloaded(self, csv_file, fake_db):
        with patch("watcher.loader.csv_loader.load_csv", return_value="sales") as load:
            classifier._route_to_db_loader(csv_file, "csv")
            classifier._route_to_db_loader(csv_file, "csv")
            assert load.call_count == 1

            with open(csv_file, "a") as f:
                f.write("\n99,9900")
            classifier._route_to_db_loader(csv_file, "csv")
            assert load.call_count == 2

    def test_failed_load_is_retried(self, csv_file, fake_db):
        """적재에 실패한 파일은 기록하지 않아 다음에 다시 시도합니다."""
        with patch("watcher.loader.csv_loader.load_csv", return_value=None) as load:
            classifier._route_to_db_loader(csv_file, "csv")
            classifier._route_to_db_loader(csv_file, "csv")
        assert load.call_count == 2

    def test_reloaded_when_table_removed_from_catalog(self, csv_file, fake_db):
        """데이터 관리 화면에서 삭제된 테이블은 같은 파일을 다시 올리면 적재됩니다."""
        with patch("watcher.loader.csv_loader.load_csv", return_value="sales") as load:
            classifier._route_to_db_loader(csv_file, "csv")
            fake_db["catalog"].clear()
            classifier._route_to_db_loader(csv_file, "csv")
        assert load.call_count == 2

    def test_state_cleared_when_file_deleted(self, csv_file, fake_db):
        from watcher.cleanup import cleanup_file

        fake_db["state"][csv_file] = {"content_hash": "x", "table_names": ["sales"]}
        with patch("watcher.cleanup._cleanup_structured_data"):
            cleanup_file(csv_file, "load_to_db")
        assert csv_file not in fake_db["state"]


@pytest.mark.unit
class TestAdoptPreviouslyLoaded:
    """해시 기록 도입 전에 적재된 파일은 변화가 없으면 다시 적재하지 않습니다."""

    def _log(self, csv_file, **overrides):
        import os
        return [{
            "action": "load_to_db", "status": "success", "target_table": "sales",
            "file_size": os.path.getsize(csv_file),
            "processed_at": datetime.now(timezone.utc) + timedelta(seconds=5),
            **overrides,
        }]

    def test_adopted_and_recorded(self, csv_file, fake_db):
        fake_db["log"] = self._log(csv_file)
        content_hash = file_state.compute_hash(csv_file)
        assert file_state.is_already_loaded(csv_file, content_hash)
        assert fake_db["state"][csv_file]["content_hash"] == content_hash

    @pytest.mark.parametrize("overrides", [
        {"file_size": 1},
        {"processed_at": datetime(2020, 1, 1, tzinfo=timezone.utc)},
        {"status": "failed"},
        {"action": "delete"},
    ])
    def test_not_adopted_when_changed(self, csv_file, fake_db, overrides):
        fake_db["log"] = self._log(csv_file, **overrides)
        assert not file_state.is_already_loaded(csv_file, file_state.compute_hash(csv_file))
