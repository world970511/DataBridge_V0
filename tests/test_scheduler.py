"""
배치 스케줄러 테스트.

jobs/scheduler.py의 cron 매칭(요일, 시간대)과 실행 판단을 테스트합니다.

실행:
    pytest tests/test_scheduler.py -v -m unit
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from jobs import scheduler
from jobs.scheduler import _cron_matches

KST = ZoneInfo("Asia/Seoul")
# 2026-01-04는 일요일
SUNDAY = datetime(2026, 1, 4, 9, 0)


@pytest.mark.unit
class TestCronDayOfWeek:
    """요일 필드는 cron 표준(0·7=일, 1=월 ... 6=토)을 따릅니다."""

    @pytest.mark.parametrize("field, expected", [
        ("0", {0}), ("7", {0}), ("1", {1}), ("6", {6}),
        ("1-5", {1, 2, 3, 4, 5}), ("5-7", {5, 6, 0}), ("0,6", {0, 6}), ("6,7", {6, 0}),
        ("*/2", {0, 2, 4, 6}), ("*", {0, 1, 2, 3, 4, 5, 6}),
    ])
    def test_matches_standard_days(self, field, expected):
        matched = {
            offset for offset in range(7)
            if _cron_matches(f"0 9 * * {field}", SUNDAY + timedelta(days=offset))
        }
        assert matched == expected


@pytest.mark.unit
class TestCheckAndRunJobs:
    """_check_and_run_jobs() — 설정된 시간대 기준으로 실행 여부를 판단합니다."""

    def _run(self, utc_now, cron, last_run=None):
        """utc_now 시점에 작업 하나를 확인했을 때 실행 스레드가 시작됐는지 반환."""
        job = {"id": 1, "job_name": "j", "cron_expr": cron, "last_run_at": last_run}
        fake_datetime = MagicMock()
        fake_datetime.now.side_effect = lambda tz: utc_now.astimezone(tz)
        scheduler._running_jobs.clear()
        with patch("db.connection.execute_query", return_value=[job]), \
             patch.object(scheduler, "get_timezone", return_value=KST), \
             patch.object(scheduler, "datetime", fake_datetime), \
             patch.object(scheduler.threading, "Thread") as mock_thread:
            scheduler._check_and_run_jobs()
        scheduler._running_jobs.clear()
        return mock_thread.called

    def test_cron_uses_configured_timezone(self):
        """'0 7 * * *'은 한국 시간 07:00(UTC 22:00)에 실행됩니다."""
        assert self._run(datetime(2026, 1, 4, 22, 0, tzinfo=timezone.utc), "0 7 * * *")
        assert not self._run(datetime(2026, 1, 4, 7, 0, tzinfo=timezone.utc), "0 7 * * *")

    def test_not_run_twice_in_same_minute(self):
        """last_run_at이 다른 시간대로 저장되어 있어도 같은 분이면 다시 실행하지 않습니다."""
        now = datetime(2026, 1, 4, 22, 0, 30, tzinfo=timezone.utc)
        assert not self._run(now, "0 7 * * *", last_run=now - timedelta(seconds=20))
        assert self._run(now, "0 7 * * *", last_run=now - timedelta(days=1))

    def test_invalid_timezone_falls_back_to_utc(self):
        """잘못된 시간대 설정은 UTC로 대체됩니다."""
        with patch("config.settings.get_settings") as mock_settings:
            mock_settings.return_value.scheduler_timezone = "Korea/Nowhere"
            assert scheduler.get_timezone() == timezone.utc


@pytest.mark.unit
class TestSchedulerLoop:
    """_scheduler_loop() — UI에서 중지하면 작업을 실행하지 않습니다."""

    @pytest.mark.parametrize("enabled", [True, False])
    def test_respects_enabled_flag(self, enabled):
        stop_event = MagicMock()
        stop_event.is_set.side_effect = [False, True]
        with patch.object(scheduler, "_stop_event", stop_event), \
             patch.object(scheduler, "_beat", return_value=enabled), \
             patch.object(scheduler, "_check_and_run_jobs") as mock_check:
            scheduler._scheduler_loop()
        assert mock_check.called is enabled
        assert 0 < stop_event.wait.call_args[0][0] <= 60.05
