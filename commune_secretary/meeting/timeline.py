"""Временные границы собрания (ТЗ §15) и поиск страницы собрания (ТЗ §13).

Все продуктовые даты — Europe/Moscow (переиспользуется clock.DEFAULT_TZ).
Конец после полуночи — следующий календарный день. Неизвестные границы не
придумываются; 06:00 среды — техническая граница, не время окончания.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from commune_secretary.clock import tz_of
from commune_secretary.yougile.models import MeetingPage

from .header import parse_meeting_date_from_title
from .models import TimeBoundaries

# Техническая верхняя граница автоматического сбора (ТЗ §4.3, §15.2):
# среда 06:00 MSK, следующая за датой собрания.
COLLECTION_WD = 2  # среда
COLLECTION_TIME = (6, 0)
MSK = tz_of()


def parse_time_hhmm(value: str) -> tuple[int, int] | None:
    parts = value.strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def previous_tuesday(msk_now: datetime) -> datetime:
    """Дата прошедшего вторника в Europe/Moscow (ТЗ §13).

    Если сегодня вторник — сам сегодня (запуск в среду 06:00 смотрит на вчера;
    запуск во вторник смотрит на сегодня — расписание закрепляет среду).
    """
    cur = msk_now.astimezone(MSK)
    days = (cur.weekday() - 1) % 7  # 1 = вторник
    d = (cur - timedelta(days=days)).date()
    return datetime(d.year, d.month, d.day, tzinfo=MSK)


def collection_boundary_for(meeting_date: str) -> datetime:
    """Среда 06:00 MSK после даты собрания (YYYY-MM-DD)."""
    y, m, d = (int(x) for x in meeting_date.split("-"))
    meeting_day = datetime(y, m, d, tzinfo=MSK)
    delta = (COLLECTION_WD - meeting_day.weekday()) % 7
    if delta == 0:
        delta = 7  # собрание в среду — граница в следующую среду
    b = meeting_day + timedelta(days=delta)
    return b.replace(hour=COLLECTION_TIME[0], minute=COLLECTION_TIME[1], second=0, microsecond=0)


def build_boundaries(
    meeting_date: str | None,
    start_time: str | None,
    end_time: str | None,
    *,
    end_recorded: bool,
) -> TimeBoundaries:
    """Построение границ с правилами ТЗ §15.1–15.3.

    end_recorded — было ли время окончания фактически записано в шапке
    (пустое поле == не записано).
    """
    b = TimeBoundaries(meeting_date=meeting_date or "", end_known=False)
    if meeting_date:
        b.collection_boundary = collection_boundary_for(meeting_date)

    if meeting_date and start_time:
        hm = parse_time_hhmm(start_time)
        if hm:
            y, m, d = (int(x) for x in meeting_date.split("-"))
            b.start = datetime(y, m, d, hm[0], hm[1], tzinfo=MSK)
        else:
            b.anomalies.append("MEETING_START_UNKNOWN: unparseable start")
    elif meeting_date:
        b.anomalies.append("MEETING_START_UNKNOWN")

    if meeting_date and end_time and end_recorded:
        hm = parse_time_hhmm(end_time)
        if hm and b.start is not None:
            end_day = b.start.date()
            end_dt = datetime(end_day.year, end_day.month, end_day.day, hm[0], hm[1], tzinfo=MSK)
            if end_dt < b.start:
                # конец меньше начала: следующий календарный день (ТЗ §15.1)
                end_dt += timedelta(days=1)
            b.end = end_dt
            b.end_known = True
            if (b.end - b.start) > timedelta(hours=10):
                b.anomalies.append("MEETING_DURATION_ANOMALY: duration > 10h")
        elif hm is None:
            b.anomalies.append("MEETING_END_UNKNOWN: unparseable end")
        elif b.start is None:
            b.anomalies.append("MEETING_START_UNKNOWN: end parsed but start missing")
    elif meeting_date:
        # конец не записан: остаёмся неизвестными; НЕ считаем 06:00 концом (ТЗ §15.2)
        b.anomalies.append("MEETING_END_UNKNOWN: not recorded")

    return b


@dataclass
class PageMatch:
    """Результат поиска страницы собрания (ТЗ §13)."""

    page: MeetingPage | None
    candidates: list[MeetingPage]
    ambiguity_code: str | None = None  # MEETING_PAGE_AMBIGUOUS при нескольких
    reason: str | None = None


def find_meeting_page(pages: list[MeetingPage], meeting_date: str) -> PageMatch:
    """Поиск страницы по календарной дате в названии (ТЗ §13).

    Не выбирает последнюю изменённую; не берёт протокол предыдущего собрания;
    при нескольких кандидатах фиксирует неоднозначность.
    """
    candidates = [p for p in pages if parse_meeting_date_from_title(p.title) == meeting_date]
    if not candidates:
        return PageMatch(
            None, [], None, f"MEETING_PAGE_NOT_FOUND: no page titled for {meeting_date}"
        )
    if len(candidates) == 1:
        return PageMatch(candidates[0], candidates, None, None)
    # неоднозначность: несколько страниц на одну дату — не выбираем произвольно
    return PageMatch(
        None, candidates, "MEETING_PAGE_AMBIGUOUS", f"{len(candidates)} pages match {meeting_date}"
    )
