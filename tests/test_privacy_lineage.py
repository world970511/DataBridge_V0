"""
개인정보 컬럼 계보 분석 테스트.

실행: pytest tests/test_privacy_lineage.py -m unit
"""

import pytest

from privacy.lineage import LineageError, analyze

pytestmark = pytest.mark.unit

SCHEMA = {
    "고객": ["id", "고객명", "주소", "메모", "지역", "금액"],
    "매출": ["상품", "금액"],
    "mart": ["c1", "total"],
    "v": ["who", "region"],
}
PII = {"고객": {"고객명": "name", "주소": "address", "메모": "text"}}
VIEWS = {"v": "SELECT 고객.고객명 AS who, 고객.지역 AS region FROM public.고객"}


def kinds(sql):
    return analyze(sql, SCHEMA, PII, VIEWS).kinds


@pytest.mark.parametrize("select, expected", [
    ("SELECT 고객명 AS c1, SUM(금액) AS total FROM 고객 GROUP BY 고객명", {"c1": "name"}),
    ("SELECT * FROM 고객", {"고객명": "name", "주소": "address", "메모": "text"}),
    ("SELECT k.* FROM public.고객 k", {"고객명": "name", "주소": "address", "메모": "text"}),
    ('SELECT "고객명" x FROM "고객"', {"x": "name"}),
    ("SELECT left(고객명, 1) AS a, split_part(주소, ' ', 1) AS b FROM 고객", {"a": "name", "b": "address"}),
    ("SELECT 고객명 || 주소 AS a, right(메모, 8) AS b FROM 고객", {"a": "derived", "b": "derived"}),
    ("SELECT max(고객명) AS a, string_agg(고객명, ',') AS b FROM 고객", {"a": "name", "b": "name"}),
    ("SELECT CASE WHEN 금액 > 1 THEN 고객명 ELSE 지역 END AS a FROM 고객", {"a": "name"}),
    ("WITH t AS (SELECT 고객명 AS n FROM 고객) SELECT u.n AS a FROM (SELECT n FROM t) u", {"a": "name"}),
    ("SELECT 상품 AS a FROM 매출 UNION ALL SELECT 고객명 FROM 고객", {"a": "name"}),
    ("SELECT m.상품 AS a, (SELECT 고객명 FROM 고객 k WHERE k.금액 = m.금액 LIMIT 1) AS b FROM 매출 m", {"b": "name"}),
    ("SELECT m.상품 AS a, k.고객명 AS b FROM 매출 m JOIN 고객 k ON k.금액 = m.금액", {"b": "name"}),
    ("SELECT who AS a, region AS b FROM v", {"a": "name"}),
    ("SELECT 고객::text AS a FROM 고객", {"a": "derived"}),
    ("SELECT row_to_json(k) AS a FROM 고객 k", {"a": "derived"}),
    ("SELECT (k).고객명 AS a FROM 고객 k", {"a": "derived"}),
    ("SELECT x AS a FROM unnest(ARRAY(SELECT 고객명 FROM 고객)) AS x", {"a": "derived"}),
    ("SELECT l.n AS a FROM 매출 m, LATERAL (SELECT 고객명 AS n FROM 고객 LIMIT 1) l", {"a": "derived"}),
    ("WITH RECURSIVE r AS (SELECT 고객명 AS n FROM 고객 UNION SELECT n FROM r) SELECT n AS a FROM r", {"a": "derived"}),
    ("SELECT t.b AS a FROM (SELECT 고객명 FROM 고객) AS t(b)", {"a": "name"}),
    ("SELECT DISTINCT ON (지역) 고객명 AS a, 지역 AS b FROM 고객 ORDER BY 지역", {"a": "name"}),
    ("SELECT a FROM (VALUES ('x')) AS t(a)", {}),
    ("SELECT t.x AS a FROM 고객 k, regexp_split_to_table(k.고객명, ' ') AS t(x)", {"a": "derived"}),
    ("SELECT e.value AS a FROM 고객 k, jsonb_each_text(to_jsonb(k)) e", {"a": "derived"}),
    ("SELECT e.v AS a FROM 고객 k CROSS JOIN LATERAL jsonb_each_text(to_jsonb(k)) AS e(i, v)", {"a": "derived"}),
    ("SELECT max(k.지역) AS a, g AS b FROM generate_series(1, 2) g LEFT JOIN 고객 k ON true GROUP BY g", {}),
])
def test_create_inherits_kind(select, expected):
    result = analyze(f"CREATE TABLE new AS {select}", SCHEMA, PII, VIEWS)
    assert result.kinds.get("new", {}) == expected
    assert result.targets == result.created == {"new"}


@pytest.mark.parametrize("select", [
    "SELECT 지역, COUNT(DISTINCT 고객명) AS n, SUM(금액) AS s FROM 고객 GROUP BY 지역",
    "SELECT length(고객명) AS a, 주소 LIKE '서울%' AS b FROM 고객",
    "SELECT CASE WHEN 주소 LIKE '서울%' THEN '수도권' ELSE '기타' END AS a FROM 고객",
    "SELECT 지역 AS a, row_number() OVER (PARTITION BY 고객명 ORDER BY 주소) AS b FROM 고객",
    "SELECT SUM(금액) FILTER (WHERE 고객명 = '김민수') AS a FROM 고객",
    "SELECT 상품, to_char(now(), 'YYYY-MM') AS month FROM 매출",
    "SELECT 고객명 AS a FROM masked.고객",
])
def test_statistics_are_not_masked(select):
    assert kinds(f"CREATE TABLE new AS {select}") == {}


@pytest.mark.parametrize("sql, expected", [
    ("INSERT INTO 매출 SELECT 고객명, 금액 FROM 고객", {"매출": {"상품": "name"}}),
    ("INSERT INTO 매출 (금액, 상품) SELECT 금액, 고객명 FROM 고객", {"매출": {"상품": "name"}}),
    ("WITH t AS (SELECT 고객명 n FROM 고객) INSERT INTO 매출 (상품) SELECT n FROM t", {"매출": {"상품": "name"}}),
    ("INSERT INTO 매출 VALUES ('A', 1), ((SELECT 고객명 FROM 고객 LIMIT 1), 2)", {"매출": {"상품": "name"}}),
    ("INSERT INTO 매출 VALUES ('A', 1)", {}),
    ("UPDATE 매출 SET 상품 = k.고객명 FROM 고객 k WHERE k.금액 = 매출.금액", {"매출": {"상품": "name"}}),
    ("UPDATE 고객 SET 지역 = split_part(주소, ' ', 1)", {"고객": {"지역": "address"}}),
    ("UPDATE 고객 SET 지역 = '대전' WHERE 고객명 = '김민수'", {}),
    ("DELETE FROM 고객 WHERE 고객명 = '김민수'", {}),
    ("ALTER TABLE 고객 RENAME COLUMN 고객명 TO c1", {"고객": {"c1": "name"}}),
])
def test_changes_inherit_kind(sql, expected):
    assert kinds(sql) == expected


def test_multi_statement_batch():
    """임시 테이블을 거치거나 이름을 바꿔 교체하는 배치도 추적합니다."""
    result = analyze(
        "CREATE TEMP TABLE t AS SELECT 고객명 AS n, 금액 FROM 고객;"
        "CREATE TABLE mart_new AS SELECT n AS c1, SUM(금액) AS total FROM t GROUP BY n;"
        "DROP TABLE IF EXISTS mart; ALTER TABLE mart_new RENAME TO mart; ANALYZE mart;",
        SCHEMA, PII,
    )
    assert result.kinds["mart"] == {"c1": "name"}
    assert "mart_new" not in result.kinds and "mart" in result.created


@pytest.mark.parametrize("sql", [
    "DO $$ BEGIN INSERT INTO 매출 SELECT 고객명, 1 FROM 고객; END $$",
    "CALL refresh_mart()",
    "CREATE TABLE new AS SELECT query_to_xml('SELECT * FROM 고객', true, true, '')::text AS a",
    "INSERT INTO 매출 SELECT public.lookup_name(금액), 1 FROM 매출",
    "WITH d AS (DELETE FROM 고객 RETURNING 고객명) INSERT INTO 매출 (상품) SELECT 고객명 FROM d",
    "이건 SQL이 아닙니다",
])
def test_unsupported_sql_is_reported(sql):
    with pytest.raises(LineageError):
        analyze(sql, SCHEMA, PII, functions=["Lookup_Name"])
