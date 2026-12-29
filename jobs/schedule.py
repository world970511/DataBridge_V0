"""
한국어 실행 주기를 cron 표현식으로 바꾸고, cron의 다음 실행 시각을 계산하는 모듈.

잘못된 시각에 예약되면 알아채기 어려우므로 LLM을 쓰지 않고 규칙으로 해석합니다.
cron으로 표현할 수 없거나 뜻이 분명하지 않으면 추측하지 않고 ValueError로 이유를 알립니다.

    parse_schedule("매일 아침 7시에 매출 요약 만들어줘").cron   # "0 7 * * *"
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from jobs.scheduler import _dow_matches, _field_matches

DEFAULT_HOUR = 9  # 시각을 말하지 않았을 때

_WEEKDAYS = "일월화수목금토"  # 위치가 cron 요일 번호
_HOUR_WORDS = {
    "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6,
    "일곱": 7, "여덟": 8, "아홉": 9, "열": 10, "열한": 11, "열두": 12,
}

_JOIN = r"\s*(?:,|·|/|와|과|및|하고|이랑|랑)?\s*"
_DAY = "[월화수목금토일]"
_WEEKDAY_LIST = (
    rf"{_DAY}요일(?:{_JOIN}{_DAY}요일)*"           # 월요일과 수요일
    rf"|{_DAY}(?:{_JOIN}{_DAY})*요일"              # 월·수요일
    rf"|{_DAY}(?:{_JOIN}{_DAY})+(?=\s|에|마다|$)"  # 월수금
)
_TIME = (
    r"(?:(?P<half>새벽|아침|오전|낮|점심|오후|저녁|밤)\s*)?"
    r"(?:(?P<h1>\d{1,2})\s*:\s*(?P<m1>\d{2})"
    r"|(?P<h2>\d{1,2})\s*시(?!간)(?:\s*(?:(?P<m2>\d{1,2})\s*분|(?P<m3>반)))?)"
    r"|(?P<noon>정오)|(?P<midnight>자정)"
)
_TIME_RE = re.compile(_TIME)
_TIME_PLAIN = re.sub(r"\?P<\w+>", "?:", _TIME)  # 다른 패턴 안에 넣기 위해 그룹 이름을 뺀 것
_RANGE_RE = re.compile(r"\s*(?:부터|~|-)")

_UNSUPPORTED = re.compile(
    r"격주|격일|격월|분기\s*마다|매\s*분기|매년|해마다"
    r"|\d+\s*(?:일|주|주일|개월|달)\s*(?:마다|간격)|(?:이틀|사흘|나흘|보름)\s*마다"
    r"|(?:하루에?|매일)\s*(?:\d+|두|세|네)\s*번(?!째)"
    r"|(?:매월|매달|매\s*월)\s*(?:말일|마지막|말\b|첫|둘째|셋째|넷째)"
)
_MINUTES = re.compile(r"(\d+)\s*분\s*(?:마다|간격(?:으로)?)")
_HOURS = re.compile(r"(?:(\d+)|한)\s*시간\s*(?:마다|간격(?:으로)?)|매\s*시간(?:마다)?|매시(?=\s|\d)")
_WEEKLY = re.compile(
    rf"매\s*주\s*(?P<days>{_WEEKDAY_LIST})|(?P<days2>{_DAY}요일(?:{_JOIN}{_DAY}요일)*)\s*마다"
)
_WORKDAYS = re.compile(
    rf"(?:매\s*주\s*)?(?:(?P<work>평일|주중|월(?:요일)?\s*(?:~|-|부터)\s*금(?:요일)?(?:까지)?)|(?P<weekend>주말))"
    rf"(?=\s*(?:마다|(?:에는|에)?\s*(?:{_TIME_PLAIN})))"
)
_MONTHLY = re.compile(rf"(?:매\s*월|매달|달마다)\s*(?P<dates>\d{{1,2}}일(?:{_JOIN}\d{{1,2}}일)*)")
# "매일경제"처럼 이름의 일부인 경우는 제외
_DAILY = re.compile(
    r"매일(?!경제|신문|방송|유업|홀딩스)|날마다|하루에?\s*한\s*번"
    r"|매\s*(?=아침|새벽|저녁|밤)|(?=(?:아침|새벽|저녁|밤)마다)"
)
_VAGUE = re.compile(r"매\s*주(?!\s*(?:평일|주중|주말))|매\s*월|매달|달마다")


class IncompleteSchedule(ValueError):
    """'매주', '매월'만 있고 요일이나 날짜가 없는 경우."""


@dataclass
class Schedule:
    cron: str
    rest: str                   # 주기 표현을 뺀 나머지 요청
    explicit: bool              # 시각이나 요일·날짜를 직접 말했는지
    notes: list[str] = field(default_factory=list)


def has_recurrence(text: str) -> bool:
    """반복 주기를 나타내는 표현이 있는지 확인 (지원하지 않는 주기 포함)."""
    patterns = (_UNSUPPORTED, _MINUTES, _HOURS, _WEEKLY, _WORKDAYS, _MONTHLY, _DAILY, _VAGUE)
    return any(pattern.search(text) for pattern in patterns)


def mentions_time(text: str) -> bool:
    """'9시', '정오', '말일에'처럼 실행 시점으로 볼 수 있는 표현이 있는지 확인."""
    return bool(_TIME_RE.search(text) or re.search(r"말일에", text))


def parse_schedule(text: str) -> Optional[Schedule]:
    """
    요청에서 실행 주기를 찾아 cron으로 변환.

    Returns: 주기 표현이 없으면 None.
    Raises: ValueError — 주기는 있지만 예약할 수 없거나 정보가 부족할 때.
    """
    text = re.sub(
        rf"(?<![가-힣])({'|'.join(sorted(_HOUR_WORDS, key=len, reverse=True))})\s*시(?!간)",
        lambda m: f"{_HOUR_WORDS[m.group(1)]}시", text,
    )
    found = _UNSUPPORTED.search(text)
    if found:
        raise ValueError(
            f"'{found.group().strip()}' 주기는 예약할 수 없습니다. "
            "매일, 매주 특정 요일, 매월 특정 날짜, N시간마다, N분마다만 지원합니다."
        )

    found = _MINUTES.search(text)
    if found:
        every = int(found.group(1))
        if every == 60:
            return _interval(text, found, "0 * * * *")
        if not 0 < every < 60 or 60 % every:
            raise ValueError("분 간격은 60을 나눌 수 있는 값(5, 10, 15, 20, 30 등)만 가능합니다.")
        return _interval(text, found, f"*/{every} * * * *")

    found = _HOURS.search(text)
    if found:
        every = int(found.group(1) or 1)
        if not 0 < every <= 24 or 24 % every:
            raise ValueError("시간 간격은 24를 나눌 수 있는 값(1, 2, 3, 4, 6, 8, 12, 24)만 가능합니다.")
        hours = "*" if every == 1 else "0" if every == 24 else f"*/{every}"
        return _interval(text, found, f"0 {hours} * * *")

    notes: list[str] = []
    date_field, day_field, daily = "*", "*", False
    found = _WORKDAYS.search(text)
    if found:
        day_field = "0,6" if "주말" in found.group() else "1-5"
    elif found := _WEEKLY.search(text):
        days = found.group("days") or found.group("days2")
        letters = re.findall(_DAY, days.replace("요일", ""))
        day_field = ",".join(str(n) for n in sorted({_WEEKDAYS.index(letter) for letter in letters}))
    elif found := _MONTHLY.search(text):
        dates = sorted({int(n) for n in re.findall(r"\d+", found.group("dates"))})
        if dates[0] < 1 or dates[-1] > 31:
            raise ValueError("날짜는 1일부터 31일까지만 지정할 수 있습니다.")
        if dates[-1] > 28:
            notes.append(f"{dates[-1]}일이 없는 달에는 실행되지 않습니다.")
        date_field = ",".join(map(str, dates))
    elif found := _DAILY.search(text):
        daily = True
    else:
        if found := _VAGUE.search(text):
            unit = "요일" if "주" in found.group() else "날짜"
            raise IncompleteSchedule(f"실행할 {unit}도 함께 적어 주세요. (예: 매주 월요일 9시에, 매월 1일 9시에)")
        return None

    minute, hours, end, time_notes = _parse_times(text, found.end())
    # "매주 월요일에"는 실행 주기지만 "매주 월요일 매출"은 데이터의 범위일 수 있음
    dated = not daily and ("마다" in found.group() or re.match(r"\s*(?:에|마다)", text[found.end():]) is not None)
    timed = hours is not None
    if not timed:
        minute, hours = 0, [DEFAULT_HOUR]
        time_notes = [f"시각을 말하지 않아 {DEFAULT_HOUR:02d}:00으로 정했습니다."]
    cron = f"{minute} {','.join(map(str, hours))} {date_field} * {day_field}"
    return Schedule(cron, _remove(text, found.start(), end), timed or dated, notes + time_notes)


def _interval(text: str, found: re.Match, cron: str) -> Schedule:
    if re.search(r"\d\s*시?\s*(?:부터|~)", text):
        raise ValueError("특정 시간대에만 반복하는 주기는 채팅으로 예약할 수 없습니다. 관리자 화면에서 cron으로 등록해 주세요.")
    return Schedule(cron, _remove(text, found.start(), found.end()), True)


def _parse_times(text: str, start: int) -> tuple[int, Optional[list[int]], int, list[str]]:
    """주기 표현 뒤의 시각을 읽어 (분, 시 목록, 끝 위치, 안내)를 반환. 시각이 없으면 시 목록이 None."""
    lead = re.compile(r"\s*(?:에는|에|마다)?[\s,]*").match(text, start)
    found = _TIME_RE.match(text, lead.end())
    if not found:
        # "수집해줘, 매일. 시각은 7시에"처럼 떨어져 있으면 하나뿐일 때만 사용
        others = [
            m for m in _TIME_RE.finditer(text)
            if re.match(r"\s*(?:에|마다)(?!서)", text[m.end():]) and not _RANGE_RE.match(text, m.end())
        ]
        if len(others) > 1:
            raise ValueError("실행할 시각이 여러 개로 보입니다. '매일 7시에'처럼 주기 바로 뒤에 적어 주세요.")
        if not others:
            return 0, None, lead.end(), []
        found = others[0]
        minute, hour, notes = _to_time(found, None)
        return minute, [hour], start, notes

    times, notes, half = [], [], None
    while found:
        if _RANGE_RE.match(text, found.end()):
            raise ValueError("시간 범위로는 예약할 수 없습니다. 실행할 시각을 하나씩 적어 주세요.")
        half = found.group("half") or half
        minute, hour, found_notes = _to_time(found, half)
        times.append((minute, hour))
        notes = notes or found_notes
        end = found.end()
        joined = re.compile(r"\s*(?:,|·|와|과|및|하고|이랑|랑)\s*").match(text, end)
        found = _TIME_RE.match(text, joined.end()) if joined else None
    minutes = {minute for minute, _ in times}
    if len(minutes) > 1:
        raise ValueError("분이 서로 다른 시각은 한 작업으로 예약할 수 없습니다. 작업을 나누어 요청해 주세요.")
    end = re.compile(r"\s*(?:에는|에|마다)?").match(text, end).end()
    return minutes.pop(), sorted({hour for _, hour in times}), end, notes


def _to_time(found: re.Match, half: Optional[str]) -> tuple[int, int, list[str]]:
    if found.group("noon"):
        return 0, 12, []
    if found.group("midnight"):
        return 0, 0, []
    half = found.group("half") or half
    hour = int(found.group("h1") or found.group("h2"))
    minute = 30 if found.group("m3") else int(found.group("m1") or found.group("m2") or 0)
    if hour > 24 or minute > 59:
        raise ValueError(f"'{found.group().strip()}'은(는) 올바른 시각이 아닙니다.")
    hour %= 24

    notes = []
    if half in ("오후", "저녁") and hour < 12:
        hour += 12
    elif half in ("낮", "점심") and 1 <= hour <= 6:
        hour += 12
    elif half == "밤":
        hour = 0 if hour == 12 else hour + 12 if 6 <= hour < 12 else hour
    elif half in ("오전", "아침", "새벽") and hour == 12:
        hour = 0
    elif half is None and 1 <= hour <= 6 and not found.group("h1"):
        notes.append(f"오전·오후를 말하지 않아 {hour:02d}:{minute:02d}(오전)으로 정했습니다.")
    return minute, hour, notes


def _remove(text: str, start: int, end: int) -> str:
    return re.sub(r"\s+", " ", f"{text[:start]} {text[end:]}").strip(" ,.")


def next_runs(cron: str, after: datetime, count: int = 1) -> list[datetime]:
    """
    cron이 다음에 실행될 시각 목록. 실행될 날이 없거나 형식이 잘못되면 빈 목록.

    스케줄러와 같은 함수로 판단하므로 실제 실행 시각과 일치합니다.
    """
    parts = cron.split()
    if len(parts) != 5:
        return []
    minute_field, hour_field, date_field, month_field, day_field = parts
    minutes = [m for m in range(60) if _field_matches(minute_field, m, 0, 59)]
    hours = [h for h in range(24) if _field_matches(hour_field, h, 0, 23)]
    if not minutes or not hours:
        return []

    runs = []
    midnight = after.replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in range(366 * 8):  # 윤년의 2월 29일까지 포함
        day = midnight + timedelta(days=offset)
        if not (_field_matches(month_field, day.month, 1, 12)
                and _field_matches(date_field, day.day, 1, 31) and _dow_matches(day_field, day)):
            continue
        for hour in hours:
            for minute in minutes:
                run = day.replace(hour=hour, minute=minute)
                if run > after:
                    runs.append(run)
                    if len(runs) == count:
                        return runs
    return runs
