"""
배치 작업 스케줄러.

batch_jobs 테이블에 등록된 활성 작업을 cron 표현식에 따라 주기적으로 실행합니다.
worker 프로세스(app/main.py)가 start()/stop()으로 스레드를 관리합니다.
외부 의존 없이 threading 기반으로 동작합니다.

동작 방식:
    1. 매분 정각에 scheduler_state에 heartbeat를 남기고 사용 여부(enabled)를 확인
    2. batch_jobs에서 활성 작업 목록을 조회
    3. 각 작업의 cron_expr을 SCHEDULER_TIMEZONE(기본 Asia/Seoul) 기준 현재 시각과 비교
    4. 실행 시각이 맞으면 executor.execute_job()으로 실행
    5. 동시 실행 방지: 이미 실행 중인 작업은 건너뜀

UI는 다른 프로세스에서 동작하므로 get_status()와 set_enabled()로 DB를 통해
상태를 조회하고 제어합니다. worker가 꺼져 있던 동안의 작업은 나중에 실행되지 않습니다.
"""

import logging
import threading
from datetime import datetime, timezone, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# 스케줄러 상태 (worker 프로세스 내부)
_scheduler_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()
_running_jobs: set[int] = set()  # 현재 실행 중인 job_id
_running_lock = threading.Lock()

# heartbeat가 이 시간(초)보다 오래되면 worker가 응답하지 않는 것으로 판단
_HEARTBEAT_TIMEOUT = 150


def start():
    """
    배치 스케줄러를 데몬 스레드로 시작.

    이미 실행 중이면 아무 동작도 하지 않습니다.
    """
    global _scheduler_thread

    if is_running():
        logger.warning("Batch scheduler is already running")
        return

    _stop_event.clear()
    _scheduler_thread = threading.Thread(
        target=_scheduler_loop,
        name="batch-scheduler",
        daemon=True,
    )
    _scheduler_thread.start()
    logger.info(f"Batch scheduler started (timezone: {get_timezone()})")


def stop():
    """
    배치 스케줄러를 중지.

    현재 실행 중인 작업이 완료될 때까지 기다리지 않습니다.
    """
    global _scheduler_thread

    if not is_running():
        return

    _stop_event.set()
    _scheduler_thread.join(timeout=10)
    _scheduler_thread = None
    logger.info("Batch scheduler stopped")


def is_running() -> bool:
    """이 프로세스에서 스케줄러 스레드가 실행 중인지 반환."""
    return _scheduler_thread is not None and _scheduler_thread.is_alive()


def get_timezone() -> tzinfo:
    """cron 표현식을 해석할 시간대. 설정값이 잘못되면 UTC를 사용합니다."""
    from config.settings import get_settings

    name = get_settings().scheduler_timezone
    try:
        return ZoneInfo(name)
    except Exception:
        logger.error(f"Invalid SCHEDULER_TIMEZONE '{name}', falling back to UTC")
        return timezone.utc


def get_status() -> dict:
    """
    worker에서 동작하는 스케줄러의 상태를 DB에서 조회 (UI용).

    Returns:
        {"enabled": 사용 여부, "alive": worker의 heartbeat가 최근에 있었는지}
    """
    from db.connection import execute_query

    try:
        rows = execute_query(
            """
            SELECT enabled,
                   COALESCE(heartbeat_at > NOW() - make_interval(secs => %s), FALSE) AS alive
            FROM scheduler_state WHERE id = 1
            """,
            (_HEARTBEAT_TIMEOUT,),
        )
        if rows:
            return {"enabled": rows[0]["enabled"], "alive": rows[0]["alive"]}
    except Exception as e:
        logger.error(f"Failed to read scheduler status: {e}")
    return {"enabled": False, "alive": False}


def set_enabled(enabled: bool):
    """스케줄러 자동 실행을 켜거나 끔. worker는 다음 분부터 반영하며, 재시작 후에도 유지됩니다."""
    from db.connection import execute_command

    execute_command("UPDATE scheduler_state SET enabled = %s WHERE id = 1", (enabled,))
    logger.info(f"Batch scheduler {'enabled' if enabled else 'disabled'}")


def _scheduler_loop():
    """스케줄러 메인 루프. 매분 정각에 활성 작업을 확인합니다."""
    while not _stop_event.is_set():
        try:
            if _beat():
                _check_and_run_jobs()
        except Exception as e:
            logger.error(f"Scheduler check failed: {e}")

        # 고정 간격으로 쉬면 오차가 쌓여 특정 분을 건너뛸 수 있으므로 다음 정각까지 대기
        now = datetime.now()
        _stop_event.wait(60 - now.second - now.microsecond / 1_000_000 + 0.05)


def _beat() -> bool:
    """heartbeat를 갱신하고 스케줄러 사용 여부를 반환."""
    from db.connection import get_cursor

    with get_cursor() as cur:
        cur.execute(
            "UPDATE scheduler_state SET heartbeat_at = NOW() WHERE id = 1 RETURNING enabled"
        )
        row = cur.fetchone()
    return bool(row and row[0])


def _check_and_run_jobs():
    """활성 작업을 확인하고 실행 시각이 맞는 작업을 실행."""
    from db.connection import execute_query

    try:
        jobs = execute_query(
            """
            SELECT id, job_name, cron_expr, last_run_at
            FROM batch_jobs
            WHERE is_active = TRUE
            """
        )
    except Exception as e:
        logger.error(f"Failed to fetch active jobs: {e}")
        return

    tz = get_timezone()
    now = datetime.now(tz)

    for job in jobs:
        job_id = job["id"]
        job_name = job["job_name"]
        cron_expr = job["cron_expr"]
        last_run = job["last_run_at"]

        # cron 매칭 확인
        if not _cron_matches(cron_expr, now):
            continue

        # 같은 분에 이미 실행했는지 확인 (last_run_at은 TIMESTAMPTZ)
        if last_run and _same_minute(last_run.astimezone(tz), now):
            continue

        # 동시 실행 방지
        with _running_lock:
            if job_id in _running_jobs:
                logger.debug(f"Job already running: {job_name} (id={job_id})")
                continue
            _running_jobs.add(job_id)

        # 별도 스레드에서 실행
        thread = threading.Thread(
            target=_run_job_thread,
            args=(job_id, job_name),
            name=f"job-{job_id}-{job_name}",
            daemon=True,
        )
        thread.start()
        logger.info(f"Scheduled job started: {job_name} (id={job_id})")


def _same_minute(a: datetime, b: datetime) -> bool:
    return a.replace(second=0, microsecond=0) == b.replace(second=0, microsecond=0)


def _run_job_thread(job_id: int, job_name: str):
    """작업 실행 스레드."""
    try:
        from jobs.executor import execute_job
        result = execute_job(job_id)

        if result["success"]:
            logger.info(f"Scheduled job completed: {job_name} (id={job_id})")
        else:
            logger.warning(
                f"Scheduled job failed: {job_name} (id={job_id}), "
                f"error={result['message']}"
            )
    except Exception as e:
        logger.error(f"Scheduled job exception: {job_name} (id={job_id}), error={e}")
    finally:
        with _running_lock:
            _running_jobs.discard(job_id)


def _cron_matches(cron_expr: str, dt: datetime) -> bool:
    """
    간단한 cron 표현식 매칭.

    5개 필드: 분 시 일 월 요일 (0=일요일 또는 7=일요일)
    지원 형식: 숫자, *, */N, N-M, N,M,...

    Args:
        cron_expr: cron 표현식 (예: "0 7 * * *")
        dt: 비교할 datetime (SCHEDULER_TIMEZONE 기준).

    Returns:
        현재 시각이 cron 표현식과 매칭되면 True.
    """
    try:
        parts = cron_expr.strip().split()
        if len(parts) != 5:
            return False

        minute, hour, day, month, dow = parts

        return (
            _field_matches(minute, dt.minute, 0, 59) and
            _field_matches(hour, dt.hour, 0, 23) and
            _field_matches(day, dt.day, 1, 31) and
            _field_matches(month, dt.month, 1, 12) and
            _dow_matches(dow, dt)
        )
    except Exception:
        return False


def _dow_matches(field: str, dt: datetime) -> bool:
    """요일 필드 매칭. cron 표준에 따라 0과 7은 일요일, 1은 월요일입니다."""
    value = dt.isoweekday() % 7  # isoweekday: 월=1 ... 일=7
    if _field_matches(field, value, 0, 6):
        return True
    # "7", "5-7"처럼 일요일을 7로 쓴 경우 ("*/N"은 0 기준으로만 계산)
    return value == 0 and not field.startswith("*/") and _field_matches(field, 7, 0, 7)


def _field_matches(field: str, value: int, min_val: int, max_val: int) -> bool:
    """
    cron 필드 하나가 값과 매칭되는지 확인.

    지원 형식:
    - "*"       → 모든 값
    - "5"       → 정확히 5
    - "*/10"    → 0, 10, 20, 30, ...
    - "1-5"     → 1, 2, 3, 4, 5
    - "1,3,5"   → 1, 3, 5
    """
    if field == "*":
        return True

    # 콤마로 구분된 복수 값
    if "," in field:
        return any(_field_matches(sub.strip(), value, min_val, max_val) for sub in field.split(","))

    # 범위 (N-M)
    if "-" in field and "/" not in field:
        try:
            start, end = field.split("-")
            return int(start) <= value <= int(end)
        except ValueError:
            return False

    # 스텝 (*/N 또는 N-M/S)
    if "/" in field:
        try:
            base, step = field.split("/")
            step = int(step)
            if step <= 0:
                return False

            if base == "*":
                return value % step == 0
            elif "-" in base:
                start, end = base.split("-")
                start, end = int(start), int(end)
                if start <= value <= end:
                    return (value - start) % step == 0
                return False
            else:
                start = int(base)
                return value >= start and (value - start) % step == 0
        except (ValueError, ZeroDivisionError):
            return False

    # 정확한 값
    try:
        return value == int(field)
    except ValueError:
        return False
