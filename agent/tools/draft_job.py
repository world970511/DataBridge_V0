"""
채팅 요청을 배치 작업 초안으로 바꾸는 도구.

"매일 7시에 이 URL 수집해줘"를 작업 종류, 설정값, cron으로 바꿔 승인 요청으로 남깁니다.
관리자가 승인 관리 화면에서 확인해야 등록되며, 초안을 만드는 동안에는 URL에 접속하거나
SQL을 실행하지 않습니다.

- URL이 있으면 웹 수집(web_fetch)
- URL이 없으면 LLM이 만든 SQL로 마트 갱신(mart_refresh)
"""

import logging
import re
from datetime import datetime
from typing import Optional
from urllib.parse import unquote, urlsplit

from agent._audit import log_action
from db.connection import execute_query
from jobs.schedule import IncompleteSchedule, Schedule, has_recurrence, mentions_time, next_runs, parse_schedule

logger = logging.getLogger(__name__)

_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"'`)\]}」』]+", re.IGNORECASE)
_PARTICLE = re.compile(
    r"(?<=[A-Za-z0-9/=_\-%])(?:에서|에|의|을|를|로|으로|은|는|이|가|와|과|도)$"
)
_CRAWL = re.compile(r"수집|크롤|긁어|스크랩|가져와|가져오")
_EXPLICIT = re.compile(r"배치|batch|스케줄|cron|예약\s*(?:해\s*줘|해주|작업|실행|등록|걸어)|자동으로|자동\s*(?:실행|수집|갱신)|주기적|정기적", re.IGNORECASE)
_CREATE = re.compile(r"등록|추가|만들|생성|설정|예약\s*(?:해|걸)|수집|크롤|갱신|업데이트|정리|집계|저장|적재|실행\s*(?:해\s*줘|해주|하도록|되도록)")
# 조회나 관리 요청이면 새 작업을 만들지 않음
_OTHER = re.compile(r"보여|알려|조회|목록|리스트|이력|방법|언제|어떻게|있어|있나|\?|중지|멈춰|삭제|지워|취소|비활성|꺼\s*줘")
_POLITE = re.compile(r"수\s*있\S*|줄래\S*|가능\S*|될까\S*")  # "집계해줄 수 있어?"
_SECRET_IN_URL = re.compile(r"([?&][^=&\s]*(?:key|token|secret)[^=&\s]*=)[^&\s]{8,}", re.IGNORECASE)
_TABLE = re.compile(r"([A-Za-z가-힣_][\w가-힣]*)\s*(?:이?라는\s*)?테이블(?:에|로)")
_NOT_NAMES = {"이", "그", "저", "새", "새로운", "해당", "하나의", "별도", "같은", "한", "내부", "라는", "이라는"}
_TABLE_NUMBER = re.compile(r"(\d+|첫|두|세|네)\s*번째?\s*(?:표|테이블)(?!에|로)")
_ORDINALS = {"첫": 1, "두": 2, "세": 3, "네": 4}
_REFRESH = re.compile(r"갱신|업데이트|다시\s*만들|새로\s*고침|최신")
_LATEST_ONLY = re.compile(r"최신\s*(?:결과|데이터|값|것)?만|덮어\s*쓰|교체|누적하지")

_HELP = (
    "주기와 할 일을 함께 적어 주세요.\n\n"
    "- `매일 아침 7시에 https://example.com/prices 수집해줘`\n"
    "- `매주 월요일 9시에 지난주 매출을 제품별로 집계해줘`"
)


def is_job_request(question: str) -> bool:
    """배치 작업을 새로 예약하려는 요청인지 판단."""
    text = _URL.sub(" ", question)
    has_url = text != question
    recurring = has_recurrence(text)
    explicit = bool(_EXPLICIT.search(text))
    asks_other = bool(_OTHER.search(_POLITE.sub(" ", text)))
    if has_url and _CRAWL.search(text) and (recurring or not asks_other):
        return True
    if asks_other or not _CREATE.search(text):
        return False
    if has_url or explicit:
        return recurring or bool(re.search(r"등록|추가|설정|예약\s*(?:해|걸)", text))
    if not recurring:
        return False
    # "매월 매출 집계해줘"는 월별 조회일 수 있으므로 실행 시점까지 말한 경우만
    try:
        schedule = parse_schedule(text)
    except IncompleteSchedule:
        return False
    except ValueError:
        return mentions_time(text)  # 지원하지 않는 주기임을 안내
    return schedule is not None and schedule.explicit


def draft_job(question: str, user_id: str = "system") -> dict:
    """요청을 해석해 승인 대기 중인 배치 작업 초안을 만들고 채팅 응답을 반환."""
    from approval.job_request import create_job_request

    try:
        urls = [_clean_url(match.group()) for match in _URL.finditer(question)]
        text = _URL.sub(" ", question)
        schedule = parse_schedule(text)
        if schedule is None:
            raise ValueError(f"실행할 주기를 알 수 없습니다. {_HELP}")
        if len(set(urls)) > 1:
            raise ValueError("작업 하나는 URL 하나만 수집합니다. URL마다 나누어 요청해 주세요.")
        if urls:
            job = _draft_web_fetch(urls[0], text)
        else:
            job = _draft_mart(schedule, user_id)
        job["cron_expr"] = schedule.cron
        job["description"] = _SECRET_IN_URL.sub(r"\1***", question.strip())[:300]
        notes = schedule.notes + job.pop("notes")

        request_id = create_job_request(job, user_id)
        if not request_id:
            raise ValueError("예약 초안을 저장하지 못했습니다. 잠시 후 다시 시도해 주세요.")
    except ValueError as e:
        log_action(action_type="job_draft", query_text=question, result_summary=str(e),
                   status="failed", user_id=user_id)
        return _response(False, f"⚠️ {e}")

    return _response(True, _describe(job, notes, request_id), request_id)


def _response(success: bool, answer: str, request_id: Optional[int] = None) -> dict:
    result = {"intent": "create_job", "success": success, "answer": answer, "agent": "orchestrator"}
    if request_id:
        result["approval_id"] = request_id
    return result


def _describe(job: dict, notes: list[str], request_id: int) -> str:
    from jobs.scheduler import get_timezone
    from jobs.tasks import get_task

    tz = get_timezone()
    runs = next_runs(job["cron_expr"], datetime.now(tz), 3)
    lines = [
        f"📝 배치 작업 초안을 만들었습니다. (요청 #{request_id})", "",
        f"- **작업**: {get_task(job['job_type']).label} (`{job['job_name']}`)",
        f"- **실행 시각**: {', '.join(f'{run:%Y-%m-%d %H:%M}' for run in runs)} … (`{job['cron_expr']}`, {tz})",
    ]
    params = job["params"]
    if job["job_type"] == "web_fetch":
        mode = "실행할 때마다 누적" if params["mode"] == "append" else "최신 결과만 유지"
        lines += [f"- **URL**: {params['url']}", f"- **저장할 테이블**: `{params['table_name']}` ({mode})"]
    else:
        lines += ["", f"```sql\n{params['sql']}\n```"]
    if notes:
        lines += ["", *(f"> {note}" for note in notes)]
    lines += ["", "**아직 등록되지 않았습니다.** 관리자가 승인 관리 화면에서 확인하면 예약이 시작됩니다."]
    return "\n".join(lines)


# ============================================
# 웹 수집
# ============================================

def _clean_url(url: str) -> str:
    url = _PARTICLE.sub("", url.rstrip(".,!?;:"))
    return url if url.lower().startswith("http") else f"https://{url}"


def _draft_web_fetch(url: str, text: str) -> dict:
    from jobs.storage import check_writable
    from jobs.tasks import clean_params
    from watcher.loader._utils import sanitize_table_name

    if "${" in url:
        # 일반 사용자가 저장된 키를 자신의 서버로 보내는 초안을 만들 수 없게 함
        raise ValueError("채팅에서는 URL에 ${...} 변수를 쓸 수 없습니다. 관리자가 승인 화면에서 넣어 주세요.")

    notes = []
    if _SECRET_IN_URL.search(url):
        notes.append("URL에 API 키가 들어 있는 것 같습니다. 승인할 때 `${CRAWL_이름}`으로 바꿔 주세요.")

    names = [match.group(1) for match in _TABLE.finditer(text) if match.group(1) not in _NOT_NAMES]
    used = _used_names()
    if names:
        table_name = sanitize_table_name(names[0])
        check_writable(table_name)
    else:
        table_name = _unused_name(_name_from_url(url), used)
    params = {"url": url, "table_name": table_name}
    number = _TABLE_NUMBER.search(text)
    if number:
        params["table_number"] = _ORDINALS.get(number.group(1)) or int(number.group(1))
    if _LATEST_ONLY.search(text):
        params["mode"] = "replace"
    return {
        "job_name": _unused_name(table_name, used),
        "job_type": "web_fetch",
        "params": clean_params("web_fetch", params),
        "notes": notes,
    }


def _name_from_url(url: str) -> str:
    """https://finance.naver.com/sise/market_sum.nhn → web_finance_naver_market_sum"""
    from watcher.loader._utils import sanitize_table_name

    parts = urlsplit(url)
    host = parts.hostname or ""
    labels = host.split(".")
    if not re.fullmatch(r"[\d.]+", host) and len(labels) > 1:
        labels = [label for label in labels[:-1] if label != "www"]
        if len(labels) > 1 and labels[-1] in ("co", "go", "or", "ac", "com"):
            labels.pop()
    page = unquote(parts.path.rstrip("/").rsplit("/", 1)[-1]).rsplit(".", 1)[0]
    name = sanitize_table_name("_".join(["web", *labels, *([page] if page else [])]))
    return name.encode("utf-8")[:48].decode("utf-8", errors="ignore").rstrip("_")


def _used_names() -> set[str]:
    """작업, 테이블, 대기 중인 초안에서 이미 쓰고 있는 이름."""
    rows = execute_query(
        """
        SELECT job_name AS name FROM batch_jobs
        UNION SELECT params->>'table_name' FROM batch_jobs
        UNION SELECT tablename FROM pg_tables WHERE schemaname = 'public'
        UNION SELECT metadata->>'job_name' FROM approval_requests
              WHERE request_type = 'create_job' AND status = 'pending'
        UNION SELECT metadata->'params'->>'table_name' FROM approval_requests
              WHERE request_type = 'create_job' AND status = 'pending'
        """
    )
    return {row["name"] for row in rows}


def _unused_name(base: str, used: set[str]) -> str:
    """겹치면 번호를 붙인 이름."""
    name, number = base, 2
    while name in used:
        name, number = f"{base}_{number}", number + 1
    return name


# ============================================
# 마트 갱신
# ============================================

def _draft_mart(schedule: Schedule, user_id: str) -> dict:
    from agent.tools.create_mart import generate_mart_sql
    from jobs.tasks import clean_params
    from jobs.tasks.mart_refresh import mart_name

    request = _EXPLICIT.sub(" ", schedule.rest)
    if not re.search(r"[가-힣A-Za-z]{2,}", re.sub(r"작업|등록|추가|설정|생성|만들어|실행|해\s*줘|해주세요|으로", " ", request)):
        raise ValueError(f"무엇을 실행할지 알 수 없습니다. {_HELP}")

    notes = []
    sql = _recorded_mart_sql(schedule.rest) if _REFRESH.search(schedule.rest) else None
    if sql:
        notes.append("이 마트를 처음 만들 때 사용한 SQL입니다.")
    else:
        sql, _ = generate_mart_sql(request.strip(), user_id)
        notes.append("AI가 만든 SQL입니다. 관리자는 승인하기 전에 미리보기로 결과를 확인해 주세요.")
    params = clean_params("mart_refresh", {"sql": sql})
    name = mart_name(params["sql"])
    used = _used_names()
    if name in used:
        notes.append(f"실행할 때마다 기존 `{name}`을 새 결과로 교체합니다.")
    return {
        "job_name": _unused_name(f"refresh_{name}", used),
        "job_type": "mart_refresh",
        "params": params,
        "notes": notes,
    }


def _recorded_mart_sql(text: str) -> Optional[str]:
    """요청에 이미 있는 마트 이름이 나오면 만들 때 기록한 SQL을 반환."""
    from agent.tools.create_mart import list_marts

    lowered = text.lower()
    names = [t["table_name"] for t in list_marts() if t["table_name"].lower() in lowered]
    if not names:
        return None
    name = max(names, key=len)
    rows = execute_query(
        "SELECT sql_generated FROM audit_log WHERE action_type = 'mart_create' AND status = 'success' "
        "AND metadata->>'mart_name' = %s ORDER BY id DESC LIMIT 1",
        (name,),
    )
    if not rows:
        raise ValueError(f"`{name}`을 만든 SQL 기록이 없습니다. 관리자 화면에서 '마트 갱신' 작업으로 등록해 주세요.")
    return rows[0]["sql_generated"]
