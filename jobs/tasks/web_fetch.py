"""
웹 수집 작업 — URL의 HTML 표, CSV, JSON을 가져와 테이블에 저장.

한 번에 URL 하나를 읽습니다. 로그인이 필요하거나 JavaScript로 그려지는 페이지는 읽을 수 없으며,
그런 사이트는 별도 작업을 jobs/tasks/에 추가해야 합니다.
"""

import io
import ipaddress
import json
import logging
import os
import re
import socket
import time
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import pandas as pd
import requests

from jobs.storage import MODES, check_table_name, infer_types
from jobs.tasks import JobContext, Param, task

logger = logging.getLogger(__name__)

USER_AGENT = "DataBridge/1.0"
_TIMEOUT = (10, 30)               # 연결, 응답 대기 (초)
_MAX_SECONDS = 120                # 요청 하나를 내려받는 최대 시간
_MAX_BYTES = 20 * 1024 * 1024
_MAX_REDIRECTS = 5
_RETRY_DELAYS = (3, 10)           # 일시적 오류일 때 다시 시도하기 전 대기 (초)
_RETRY_STATUS = {429, 500, 502, 503, 504}
_SECRET = re.compile(r"\$\{(CRAWL_[A-Z0-9_]+)\}")


class _Temporary(Exception):
    """다시 시도할 만한 오류."""


# ============================================
# 가져오기
# ============================================

def _fill_secrets(url: str) -> tuple[str, list[str]]:
    """URL의 ${CRAWL_...}를 환경 변수 값으로 바꿈. API 키를 DB와 화면에 남기지 않기 위한 것입니다."""
    names = _SECRET.findall(url)
    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise ValueError(f"환경 변수가 설정되지 않았습니다: {', '.join(missing)}")
    return _SECRET.sub(lambda m: os.environ[m.group(1)], url), [os.environ[name] for name in names]


def _is_internal(url: str) -> bool:
    """
    사내망 주소인지 확인. 컨테이너 자신과 클라우드 메타데이터 주소는 항상 거부합니다.

    사내 시스템의 데이터를 수집할 수 있도록 사설 IP는 허용합니다.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("http:// 또는 https:// 주소만 사용할 수 있습니다.")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False  # 프록시가 이름을 해석하는 환경. 잘못된 주소라면 요청이 실패함
    addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    addresses = [getattr(a, "ipv4_mapped", None) or a for a in addresses]
    if any(a.is_loopback or a.is_link_local or a.is_unspecified or a.is_multicast for a in addresses):
        raise ValueError("접근할 수 없는 주소입니다.")
    return any(a.is_private for a in addresses)


def _request(url: str) -> tuple[bytes, str, Optional[str], str]:
    """(본문, Content-Type, 헤더에 명시된 인코딩, 최종 URL)을 반환."""
    internal = _is_internal(url)
    deadline = time.monotonic() + _MAX_SECONDS
    with requests.Session() as session:
        session.headers["User-Agent"] = USER_AGENT
        for _ in range(_MAX_REDIRECTS + 1):
            with session.get(url, timeout=_TIMEOUT, stream=True, allow_redirects=False) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
                    if _is_internal(url) and not internal:
                        raise ValueError("외부 사이트가 사내망 주소로 이동시켜 중단했습니다.")
                    continue
                if response.status_code in _RETRY_STATUS:
                    raise _Temporary(f"서버 응답 오류 (HTTP {response.status_code})")
                if response.status_code != 200:
                    raise ValueError(f"서버 응답 오류 (HTTP {response.status_code})")
                body = bytearray()
                for chunk in response.iter_content(65536):
                    body += chunk
                    if len(body) > _MAX_BYTES:
                        raise ValueError(f"응답이 너무 큽니다 ({_MAX_BYTES // 1024 // 1024}MB 초과).")
                    if time.monotonic() > deadline:
                        raise _Temporary("내려받는 시간이 너무 깁니다")
                content_type = response.headers.get("Content-Type", "").lower()
                charset = re.search(r"charset=[\"']?([\w-]+)", content_type)
                return bytes(body), content_type, charset and charset.group(1), url
    raise ValueError("주소 이동이 너무 많습니다.")


def _check_robots(url: str):
    """사이트의 robots.txt가 수집을 금지하면 중단. 파일이 없거나 읽을 수 없으면 허용으로 봅니다."""
    try:
        body, _, _, _ = _request(urljoin(url, "/robots.txt"))
    except (ValueError, _Temporary, requests.RequestException):
        return
    robots = RobotFileParser()
    robots.parse(body.decode("utf-8", errors="replace").splitlines())
    if not robots.can_fetch(USER_AGENT, url):
        raise ValueError("사이트의 robots.txt가 이 주소의 수집을 금지하고 있습니다.")


def fetch(url: str, check_robots: bool = True) -> tuple[bytes, str, Optional[str], str]:
    """URL을 읽음. 일시적 오류는 다시 시도하며, 오류 메시지에 API 키가 들어가지 않게 합니다."""
    full_url, secrets = _fill_secrets(url)
    try:
        if check_robots:
            _check_robots(full_url)
        for delay in (*_RETRY_DELAYS, None):
            try:
                body, content_type, charset, final_url = _request(full_url)
                return body, content_type, charset, urlsplit(final_url).path
            except (_Temporary, requests.ConnectionError, requests.Timeout) as e:
                if delay is None:
                    raise ValueError(
                        str(e) if isinstance(e, _Temporary) else "사이트에 연결할 수 없습니다."
                    ) from None
                logger.info(f"Fetch failed, retrying in {delay}s: {type(e).__name__}")
                time.sleep(delay)
    except requests.RequestException as e:
        raise ValueError(f"요청 실패: {type(e).__name__}") from None
    except ValueError as e:
        message = str(e)
        for secret in secrets:
            message = message.replace(secret, "***")
        raise ValueError(message) from None


# ============================================
# 해석
# ============================================

def _detect_format(body: bytes, content_type: str, path: str) -> str:
    start = body.lstrip(b"\xef\xbb\xbf \t\r\n")[:200].lower()
    if "json" in content_type or start[:1] in (b"{", b"["):
        return "json"
    if start.startswith(b"<?xml") and b"<html" not in body[:2000].lower():
        raise ValueError("XML 응답은 지원하지 않습니다. JSON으로 요청할 수 있는지 확인해 주세요.")
    if "csv" in content_type or path.lower().endswith((".csv", ".tsv")):
        return "csv"
    if "html" in content_type or start.startswith(b"<"):
        return "html"
    raise ValueError("형식을 알 수 없는 응답입니다. 형식을 직접 선택해 주세요.")


def _decode(body: bytes, charset: Optional[str]) -> str:
    for encoding in (charset, "utf-8-sig", "cp949"):
        try:
            if encoding:
                return body.decode("utf-8-sig" if encoding.lower() in ("utf-8", "utf8") else encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return body.decode("utf-8", errors="replace")


def _parse_csv(body: bytes, charset: Optional[str]) -> pd.DataFrame:
    text = _decode(body, charset)
    first_line = text.lstrip().split("\n", 1)[0]
    separator = max(",\t;|", key=first_line.count)
    try:
        return pd.read_csv(io.StringIO(text), sep=separator, dtype=str, keep_default_na=False)
    except (pd.errors.ParserError, pd.errors.EmptyDataError) as e:
        raise ValueError(f"CSV를 해석할 수 없습니다: {e}") from None


def _parse_json(body: bytes, charset: Optional[str], path: str) -> pd.DataFrame:
    try:
        data = json.loads(_decode(body, charset))
    except json.JSONDecodeError:
        raise ValueError("JSON을 해석할 수 없습니다.") from None

    if path:
        for key in path.split("."):
            try:
                data = data[int(key)] if isinstance(data, list) else data[key]
            except (KeyError, IndexError, ValueError, TypeError):
                raise ValueError(f"JSON에서 '{path}' 경로를 찾을 수 없습니다.") from None
        records = data if isinstance(data, list) else [data]
    else:
        records = _find_records(data)
    if not records or not all(isinstance(record, dict) for record in records):
        raise ValueError("JSON에서 행 목록을 찾을 수 없습니다. JSON 경로를 지정해 주세요.")
    # dtype을 지정하지 않으면 값이 빠진 행이 있을 때 정수가 실수로 바뀌어 긴 ID가 달라짐
    return pd.DataFrame([_flatten(record) for record in records], dtype=object)


def _flatten(record: dict, prefix: str = "") -> dict:
    """중첩된 객체를 '상위_하위' 컬럼으로 펼침."""
    result = {}
    for key, value in record.items():
        if isinstance(value, dict) and value:
            result.update(_flatten(value, f"{prefix}{key}_"))
        else:
            result[f"{prefix}{key}"] = value
    return result


def _find_records(data: Any) -> Optional[list]:
    """가장 바깥쪽에 있는 객체 목록을 찾음. 없으면 객체 하나를 한 행으로 봅니다."""
    level = [data]
    while level:
        following = []
        for node in level:
            if isinstance(node, list) and node and all(isinstance(item, dict) for item in node):
                return node
            if isinstance(node, dict):
                following.extend(node.values())
        level = following
    return [data] if isinstance(data, dict) else None


def _parse_html(body: bytes, charset: Optional[str], number: int) -> pd.DataFrame:
    from lxml import etree, html

    try:
        document = html.fromstring(body, parser=html.HTMLParser(encoding=charset))
    except (etree.ParserError, LookupError):
        document = html.fromstring(_decode(body, None) or "<html/>")
    tables = [t for t in (_read_table(element) for element in document.iter("table")) if t is not None]
    if not tables:
        raise ValueError("페이지에서 표를 찾을 수 없습니다. JavaScript로 그려지는 페이지일 수 있습니다.")
    if number == 0:
        return max(tables, key=lambda t: t.size)
    if number > len(tables):
        listing = " / ".join(
            f"{i}번 ({len(t)}행: {', '.join(map(str, t.columns[:3]))})" for i, t in enumerate(tables, 1)
        )
        raise ValueError(f"표가 {len(tables)}개뿐입니다: {listing}")
    return tables[number - 1]


def _read_table(element) -> Optional[pd.DataFrame]:
    """표 하나를 문자 그대로 읽음. pandas가 종목코드의 앞자리 0을 지우지 않게 합니다."""
    from lxml import html

    source = html.tostring(element, encoding="unicode")
    try:
        width = pd.read_html(io.StringIO(source), flavor="lxml")[0].shape[1]
        table = pd.read_html(
            io.StringIO(source), flavor="lxml", keep_default_na=False,
            converters={index: str for index in range(width)},
        )[0]
    except (ValueError, IndexError):
        return None  # 행이 없는 레이아웃용 표
    if isinstance(table.columns, pd.MultiIndex):
        table.columns = [
            "_".join(dict.fromkeys(str(part) for part in column if not str(part).startswith("Unnamed")))
            for column in table.columns
        ]
    return None if table.empty else table


# ============================================
# 작업 정의
# ============================================

def collect(params: dict) -> pd.DataFrame:
    """설정값에 따라 수집하고 자료형을 정리한 결과를 반환 (저장하지 않음)."""
    body, content_type, charset, path = fetch(params["url"], params["check_robots"])
    kind = params["format"]
    if kind == "auto":
        kind = _detect_format(body, content_type, path)
    if kind == "csv":
        rows = _parse_csv(body, charset)
    elif kind == "json":
        rows = _parse_json(body, charset, params["json_path"])
    else:
        rows = _parse_html(body, charset, params["table_number"])
    return infer_types(rows)


def _check(params: dict):
    check_table_name(params["table_name"])
    if params["table_number"] < 0:
        raise ValueError("표 번호는 0 이상이어야 합니다.")
    if urlsplit(params["url"]).scheme not in ("http", "https"):
        raise ValueError("http:// 또는 https:// 주소만 사용할 수 있습니다.")


@task(
    "web_fetch",
    "웹 수집 (표·CSV·JSON)",
    params=[
        Param("url", "URL", required=True, help="API 키는 ${CRAWL_이름}으로 적고 .env에 같은 이름으로 저장하세요."),
        Param("table_name", "저장할 테이블", required=True, help="예: web_stock_price. 없으면 새로 만듭니다."),
        Param("mode", "저장 방식", default="append", choices=MODES, help="append: 이력 누적, replace: 최신 결과만 유지"),
        Param("format", "형식", default="auto", choices=("auto", "html", "csv", "json")),
        Param("table_number", "표 번호 (HTML)", default=0, help="0이면 가장 큰 표를 사용합니다."),
        Param("json_path", "행 목록 경로 (JSON)", help="예: response.body.items.item. 비우면 자동으로 찾습니다."),
        Param("check_robots", "robots.txt 확인", default=True, help="이용이 허가된 API일 때만 끄세요."),
    ],
    preview=collect,
    check=_check,
)
def run(job: JobContext) -> int:
    return job.save(collect(job.params), job.params["table_name"], mode=job.params["mode"])
