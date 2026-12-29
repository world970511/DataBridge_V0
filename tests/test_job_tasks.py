"""
배치 작업 종류(jobs/tasks), 웹 수집(web_fetch), 수집 결과 저장(jobs/storage) 테스트.

실행:
    pytest tests/test_job_tasks.py -v -m unit
"""

import json
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from jobs import executor, storage, tasks
from jobs.tasks import Param, clean_params, list_tasks, web_fetch

HTML = """<html><head><meta charset="{charset}"></head><body>
<table><tr><td>메뉴</td></tr></table>
<table><tr><th>종목</th><th>코드</th><th>가격</th><th>등락</th></tr>
<tr><td>가나전자</td><td>005930</td><td>71,200</td><td>-1.5</td></tr>
<tr><td>다라화학</td><td>051910</td><td>302,000</td><td>-</td></tr></table></body></html>"""


@pytest.fixture
def site():
    """응답을 지정할 수 있는 로컬 HTTP 서버. pages[경로] = (상태, 헤더, 본문)"""
    pages, requested = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            entry = pages.get(self.path.split("?")[0], (404, {}, b""))
            status, headers, body = entry.pop(0) if isinstance(entry, list) else entry
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.pages, server.requested = pages, requested
    server.url = f"http://127.0.0.1:{server.server_port}"
    with patch.object(web_fetch, "_is_internal", return_value=True), \
         patch.object(web_fetch, "_RETRY_DELAYS", (0, 0)):
        yield server
    server.shutdown()
    server.server_close()


def _params(url, **changes):
    return clean_params("web_fetch", {"url": url, "table_name": "web_test", **changes})


@pytest.mark.unit
class TestRegistry:
    def test_web_fetch_is_listed(self):
        assert "web_fetch" in [t.name for t in list_tasks()]
        assert tasks.load_errors() == {}

    def test_custom_task_runs_with_defaults(self):
        with patch.dict(tasks._tasks):
            seen = {}

            @tasks.task("sample", "예시", params=[Param("count", "개수", default=3)])
            def run(job):
                seen.update(job.params, name=job.job_name)
                return 7

            assert tasks.run_task("sample", "my_job", {}) == 7
        assert seen == {"count": 3, "name": "my_job"}

    def test_concurrent_first_use(self):
        """같은 시각에 예약된 작업들이 동시에 시작해도 모두 작업 목록을 찾습니다."""
        code = (
            "import threading\n"
            "from jobs.tasks import get_task\n"
            "names = ['web_fetch', 'mart_refresh'] * 8\n"
            "gate, failed = threading.Barrier(len(names)), []\n"
            "def use(name):\n"
            "    gate.wait()\n"
            "    try: get_task(name)\n"
            "    except Exception as e: failed.append(str(e))\n"
            "threads = [threading.Thread(target=use, args=(n,)) for n in names]\n"
            "[t.start() for t in threads]; [t.join() for t in threads]\n"
            "assert not failed, failed\n"
        )
        root = Path(__file__).parent.parent
        subprocess.run([sys.executable, "-c", code], cwd=root, check=True, timeout=60)

    def test_duplicate_name_is_rejected(self):
        for name in ("sql", "web_fetch"):
            with pytest.raises(ValueError):
                tasks.task(name, "중복")(lambda job: 0)

    @pytest.mark.parametrize("changes", [
        {"url": ""}, {"url": "file:///etc/passwd"}, {"table_name": "web test; drop"}, {"table_name": ""},
        {"format": "xml"}, {"mode": "delete"}, {"table_number": "두번째"}, {"table_number": -1}, {"unknown": 1},
        {"table_name": "가" * 22},
    ])
    def test_invalid_params(self, changes):
        with pytest.raises(ValueError):
            clean_params("web_fetch", {"url": "https://example.com", "table_name": "web_a", **changes})


@pytest.mark.unit
class TestWebFetch:
    @pytest.mark.parametrize("charset", ["utf-8", "euc-kr"])
    def test_html_table(self, site, charset):
        """가장 큰 표를 고르고, 종목코드의 앞자리 0을 유지합니다."""
        site.pages["/p"] = (200, {"Content-Type": "text/html"}, HTML.format(charset=charset).encode(charset))
        rows = web_fetch.collect(_params(f"{site.url}/p"))
        assert list(rows.columns) == ["종목", "코드", "가격", "등락"]
        assert list(rows["코드"]) == ["005930", "051910"]
        assert list(rows["가격"]) == [71200, 302000]
        assert rows["등락"][0] == -1.5 and pd.isna(rows["등락"][1])

    def test_missing_table_number_lists_candidates(self, site):
        site.pages["/p"] = (200, {"Content-Type": "text/html"}, HTML.format(charset="utf-8").encode())
        with pytest.raises(ValueError, match="종목"):
            web_fetch.collect(_params(f"{site.url}/p", table_number=9))

    def test_page_without_table(self, site):
        site.pages["/p"] = (200, {"Content-Type": "text/html"}, b"<html><div id=root></div></html>")
        with pytest.raises(ValueError, match="JavaScript"):
            web_fetch.collect(_params(f"{site.url}/p"))

    def test_csv_cp949(self, site):
        body = "지역;인구\n서울;9,400,000\n부산;3,300,000\n".encode("cp949")
        site.pages["/d.csv"] = (200, {"Content-Type": "application/octet-stream"}, body)
        rows = web_fetch.collect(_params(f"{site.url}/d.csv"))
        assert rows.to_dict("list") == {"지역": ["서울", "부산"], "인구": [9400000, 3300000]}

    @pytest.mark.parametrize("path", ["", "response.body.items"])
    def test_json_nested(self, site, path):
        data = {"response": {"header": {"code": "00"}, "body": {"items": [
            {"id": 1, "geo": {"lat": 37.5}, "tags": ["a"]}, {"id": 2, "geo": {"lat": 35.1}, "tags": []}]}}}
        site.pages["/api"] = (200, {"Content-Type": "application/json"}, json.dumps(data).encode())
        rows = web_fetch.collect(_params(f"{site.url}/api", json_path=path))
        assert list(rows["geo_lat"]) == [37.5, 35.1]
        assert list(rows["tags"]) == ['["a"]', "[]"]

    def test_json_keeps_long_ids(self, site):
        """값이 빠진 행이 있어도 정수 ID가 실수로 바뀌지 않습니다."""
        body = b'[{"id": 123456789012345678}, {"name": "x"}]'
        site.pages["/api"] = (200, {"Content-Type": "application/json"}, body)
        assert web_fetch.collect(_params(f"{site.url}/api"))["id"][0] == 123456789012345678

    def test_json_wrong_path(self, site):
        site.pages["/api"] = (200, {"Content-Type": "application/json"}, b'{"a": []}')
        with pytest.raises(ValueError, match="경로"):
            web_fetch.collect(_params(f"{site.url}/api", json_path="b.c"))

    def test_temporary_error_is_retried(self, site):
        site.pages["/api"] = [(503, {}, b""), (200, {"Content-Type": "application/json"}, b'[{"a": 1}]')]
        assert len(web_fetch.collect(_params(f"{site.url}/api", check_robots=False))) == 1

    def test_not_found_is_not_retried(self, site):
        with pytest.raises(ValueError, match="404"):
            web_fetch.collect(_params(f"{site.url}/none", check_robots=False))
        assert site.requested == ["/none"]

    def test_robots_disallow(self, site):
        site.pages["/robots.txt"] = (200, {}, b"User-agent: *\nDisallow: /private\n")
        site.pages["/private/a"] = (200, {"Content-Type": "application/json"}, b'[{"a": 1}]')
        with pytest.raises(ValueError, match="robots"):
            web_fetch.collect(_params(f"{site.url}/private/a"))
        assert site.requested == ["/robots.txt"]
        assert len(web_fetch.collect(_params(f"{site.url}/private/a", check_robots=False))) == 1

    def test_size_limit(self, site):
        site.pages["/big"] = (200, {}, b"x" * 200_000)
        with patch.object(web_fetch, "_MAX_BYTES", 100_000), pytest.raises(ValueError, match="너무 큽니다"):
            web_fetch.collect(_params(f"{site.url}/big"))

    def test_secret_comes_from_environment(self, site, monkeypatch):
        """키는 요청에만 들어가고 설정값과 오류 메시지에는 남지 않습니다."""
        monkeypatch.setenv("CRAWL_KEY", "s3cret")
        site.pages["/api"] = (200, {"Content-Type": "application/json"}, b'[{"a": 1}]')
        params = _params(site.url + "/api?key=${CRAWL_KEY}")
        web_fetch.collect(params)
        assert "/api?key=s3cret" in site.requested
        assert "s3cret" not in json.dumps(params)

    def test_only_crawl_variables_are_replaced(self, site, monkeypatch):
        monkeypatch.setenv("POSTGRES_PASSWORD", "dbpass")
        with pytest.raises(ValueError):
            web_fetch.collect(_params(site.url + "/x?p=${POSTGRES_PASSWORD}"))
        assert not any("dbpass" in path for path in site.requested)
        with pytest.raises(ValueError, match="CRAWL_NONE"):
            web_fetch.collect(_params(site.url + "/x?p=${CRAWL_NONE}"))


@pytest.mark.unit
class TestAddressCheck:
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/", "http://localhost:8501/", "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "ftp://example.com/",
    ])
    def test_blocked(self, url):
        with pytest.raises(ValueError):
            web_fetch._is_internal(url)

    def test_private_network(self):
        assert web_fetch._is_internal("http://192.168.0.10/report")
        assert not web_fetch._is_internal("http://93.184.216.34/")

    def test_redirect_from_public_to_internal(self, site):
        site.pages["/go"] = (302, {"Location": "/inside"}, b"")
        with patch.object(web_fetch, "_is_internal", side_effect=lambda url: url.endswith("/inside")), \
             pytest.raises(ValueError, match="사내망"):
            web_fetch._request(f"{site.url}/go")
        assert "/inside" not in site.requested


@pytest.mark.unit
class TestInferTypes:
    @pytest.mark.parametrize("values, expected", [
        (["1", "2,000"], [1, 2000]),
        (["1.5", "2"], [1.5, 2.0]),
        (["007", "123"], ["007", "123"]),
        (["12%", "3%"], ["12%", "3%"]),
        (["1", "없음"], ["1", "없음"]),
        (["1234567890123456789012", "1"], ["1234567890123456789012", "1"]),
        ([True, False], [True, False]),
    ])
    def test_columns(self, values, expected):
        assert list(storage.infer_types(pd.DataFrame({"a": values}))["a"]) == expected

    def test_placeholder_becomes_empty(self):
        result = list(storage.infer_types(pd.DataFrame({"a": ["1", "-", ""]}))["a"])
        assert result[0] == 1 and pd.isna(result[1]) and pd.isna(result[2])

    def test_dates_stay_dates(self):
        frame = pd.DataFrame({"d": [pd.Timestamp("2026-01-02 09:00", tz="Asia/Seoul"), pd.NaT]})
        result = storage.infer_types(frame)["d"]
        assert result[0] == frame["d"][0] and pd.isna(result[1])
        assert storage.df_to_pg_types(result.to_frame()) == [("d", "TIMESTAMPTZ")]

    def test_column_names(self):
        assert storage._column_names(["가격", "가격", "Collected At", "1월", ""]) == \
            ["가격", "가격_2", "collected_at_2", "t_1월", "unnamed"]


@pytest.mark.unit
class TestExecuteTask:
    JOB = {"id": 1, "job_name": "j", "job_type": "web_fetch", "params": {}, "sql_text": "", "is_active": False}

    def _run(self, force, **task):
        with patch.object(executor, "execute_query", return_value=[self.JOB]), \
             patch.object(executor, "_create_history", return_value=5), \
             patch.object(executor, "_finish_history") as finish, \
             patch.object(executor, "_update_job_status"), \
             patch("notifications.dispatcher.emit_event") as emit, \
             patch.object(executor, "run_task", **task):
            return executor.execute_job(1, force=force), finish, emit

    def test_success(self):
        result, finish, emit = self._run(True, return_value=12)
        assert result["success"] and result["rows_affected"] == 12
        assert finish.call_args.args[1] == "success"
        assert emit.call_args.args[0] == "job.completed"

    def test_failure_is_recorded(self):
        result, finish, emit = self._run(True, side_effect=ValueError("표 없음"))
        assert not result["success"] and "표 없음" in result["message"]
        assert finish.call_args.args[1] == "failed"
        assert emit.call_args.args[0] == "job.failed"

    def test_inactive_job_runs_only_when_forced(self):
        result, finish, _ = self._run(False, return_value=1)
        assert not result["success"]
        finish.assert_not_called()


@pytest.mark.integration
class TestSaveRows:
    @pytest.fixture
    def table(self):
        from db.connection import execute_command
        from db.runtime_schema import ensure_runtime_schema
        ensure_runtime_schema()
        name = f"web_t_{uuid.uuid4().hex[:8]}"
        yield name
        execute_command(f'DROP TABLE IF EXISTS "{name}" CASCADE')
        execute_command("DELETE FROM catalog_tables WHERE table_name = %s", (name,))

    def _rows(self, table):
        from db.connection import execute_query
        return [dict(r) for r in execute_query(f'SELECT * FROM "{table}"')]

    def test_append_and_catalog(self, table):
        from db.connection import execute_query
        for price in ("1,000", "1,100"):
            assert storage.save_rows(pd.DataFrame([{"코드": "005930", "가격": price}]), table, "j") == 1
        rows = self._rows(table)
        assert [r["가격"] for r in rows] == [1000, 1100]
        assert rows[0]["코드"] == "005930" and rows[0]["collected_at"] < rows[1]["collected_at"]
        entry = execute_query("SELECT * FROM catalog_tables WHERE table_name = %s", (table,))[0]
        assert entry["row_count"] == 2 and entry["column_count"] == 3

    def test_replace_keeps_only_latest(self, table):
        storage.save_rows(pd.DataFrame({"a": [1, 2]}), table, "j", mode="replace")
        storage.save_rows(pd.DataFrame({"a": [3]}), table, "j", mode="replace")
        assert [r["a"] for r in self._rows(table)] == [3]
        with pytest.raises(ValueError):
            storage.save_rows(pd.DataFrame({"a": []}), table, "j", mode="replace")
        assert [r["a"] for r in self._rows(table)] == [3]

    def test_changed_columns(self, table):
        """새 컬럼은 추가하고, 자료형이 달라지면 값을 잃지 않게 넓힙니다."""
        storage.save_rows(pd.DataFrame([{"a": "1", "b": "x", "c": "-"}]), table, "j")
        storage.save_rows(pd.DataFrame([{"a": "1.5", "c": "7"}]), table, "j")
        storage.save_rows(pd.DataFrame([{"a": "품절", "b": "3"}]), table, "j")
        rows = self._rows(table)
        assert [r["a"] for r in rows] == ["1", "1.5", "품절"]
        assert [r["b"] for r in rows] == ["x", None, "3"]
        assert [r["c"] for r in rows] == [None, 7, None]

    def test_other_tables_are_protected(self, table):
        from db.connection import execute_command
        execute_command(f'CREATE TABLE "{table}" (a BIGINT)')
        for name in (table, "users"):
            with pytest.raises(ValueError, match="배치 수집으로 만든"):
                storage.save_rows(pd.DataFrame({"a": [1]}), name, "j", mode="replace")
