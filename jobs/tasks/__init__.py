"""
배치 작업 종류 등록소.

이 폴더에 파이썬 파일을 추가하고 @task로 함수를 등록하면 관리자 화면의 작업 종류에 표시됩니다.
함수는 JobContext를 받아 처리한 행 수를 반환하며, 예외를 발생시키면 실패로 기록됩니다.

    # jobs/tasks/exchange_rate.py
    import pandas as pd
    from jobs.tasks import Param, task

    @task("exchange_rate", "환율 수집", params=[Param("currency", "통화", default="USD")])
    def run(job):
        rows = pd.DataFrame([{"currency": job.params["currency"], "rate": 1380.5}])
        return job.save(rows, "web_exchange_rate")

파일은 앱과 worker가 기동할 때 읽으므로, 추가한 뒤 이미지를 다시 빌드해야 합니다.
"""

import importlib
import logging
import pkgutil
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

import pandas as pd

logger = logging.getLogger(__name__)

SQL_TYPE = "sql"  # 등록소를 거치지 않고 executor가 직접 실행하는 기본 작업


@dataclass(frozen=True)
class Param:
    """
    작업 설정값 하나. 관리자 화면의 입력 항목이 됩니다.

    default의 자료형(str, int, bool)에 따라 입력 형식이 정해지고, choices가 있으면 목록에서 고릅니다.
    """
    name: str
    label: str
    default: Any = ""
    required: bool = False
    choices: tuple = ()
    help: str = ""
    multiline: bool = False


@dataclass(frozen=True)
class JobContext:
    """작업 함수에 전달되는 실행 정보."""
    job_name: str
    params: dict
    description: str = ""

    def save(self, rows: pd.DataFrame, table_name: str, mode: str = "append") -> int:
        """수집 시각(collected_at)을 붙여 테이블에 저장하고 행 수를 반환. mode: append | replace"""
        from jobs.storage import save_rows
        return save_rows(rows, table_name, job_name=self.job_name, mode=mode)


@dataclass(frozen=True)
class Task:
    name: str
    label: str
    run: Callable[[JobContext], int]
    params: tuple[Param, ...] = ()
    preview: Optional[Callable[[dict], pd.DataFrame]] = None
    check: Optional[Callable[[dict], None]] = None


_tasks: dict[str, Task] = {}
_errors: dict[str, str] = {}
_loaded = False
_load_lock = threading.RLock()


def task(name: str, label: str, params=(), preview=None, check=None):
    """
    작업 함수를 등록하는 데코레이터.

    Args:
        name: DB에 저장되는 고유 이름.
        label: 화면에 표시할 이름.
        params: 설정값 목록 (Param).
        preview: 저장하지 않고 결과만 보여주는 함수. params를 받아 DataFrame을 반환.
        check: 등록할 때 설정값을 검사하는 함수. 잘못되면 ValueError.
    """
    def register(function):
        if name == SQL_TYPE or name in _tasks:
            raise ValueError(f"이미 사용 중인 작업 이름: {name}")
        _tasks[name] = Task(name, label, function, tuple(params), preview, check)
        return function
    return register


def _load():
    """이 폴더의 모듈을 한 번 읽음. 한 파일의 오류가 다른 작업에 영향을 주지 않습니다."""
    global _loaded
    # 같은 시각에 예약된 작업들이 동시에 부르므로, 다 읽을 때까지 기다리게 함
    with _load_lock:
        if _loaded:
            return
        for module in pkgutil.iter_modules(__path__):
            try:
                importlib.import_module(f"{__name__}.{module.name}")
            except Exception as e:
                logger.exception(f"Failed to load job task: {module.name}")
                _errors[module.name] = str(e)
        _loaded = True


def list_tasks() -> list[Task]:
    _load()
    return sorted(_tasks.values(), key=lambda t: t.label)


def load_errors() -> dict[str, str]:
    """읽지 못한 작업 파일의 {파일명: 오류}."""
    _load()
    return dict(_errors)


def get_task(name: str) -> Task:
    _load()
    if name not in _tasks:
        raise ValueError(f"알 수 없는 작업 종류입니다: {name}")
    return _tasks[name]


def clean_params(name: str, params: Optional[dict]) -> dict:
    """설정값에 기본값을 채우고 검사. 잘못되면 ValueError."""
    definition = get_task(name)
    given = params or {}
    unknown = set(given) - {p.name for p in definition.params}
    if unknown:
        raise ValueError(f"알 수 없는 설정값: {', '.join(sorted(unknown))}")

    result = {}
    for param in definition.params:
        value = given.get(param.name, param.default)
        if isinstance(value, str):
            value = value.strip()
        if isinstance(param.default, int) and not isinstance(param.default, bool):
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"{param.label}: 숫자를 입력해 주세요.") from None
        if param.required and value in ("", None):
            raise ValueError(f"{param.label}: 필수 항목입니다.")
        if param.choices and value not in param.choices:
            raise ValueError(f"{param.label}: {', '.join(map(str, param.choices))} 중에서 선택해 주세요.")
        result[param.name] = value
    if definition.check:
        definition.check(result)
    return result


def run_task(name: str, job_name: str, params: Optional[dict], description: str = "") -> int:
    """작업을 실행하고 처리한 행 수를 반환."""
    rows = get_task(name).run(JobContext(job_name, clean_params(name, params), description))
    return rows or 0
