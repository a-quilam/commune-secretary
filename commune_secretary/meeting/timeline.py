"""Временные границы собрания (ТЗ §15) и поиск страницы собрания (ТЗ §13).

Все продуктовые даты — Europe/Moscow (переиспользуется clock.DEFAULT_TZ).
Конец после полуночи — следующий календарный день. Неизвестные границы не
придумываются; 06:00 среды — техническая граница, не время окончания.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from commune_secretary.clock import tz_of
from commune_secretary.yougile.models import MeetingPage

from .header import parse_clock, parse_meeting_date_from_title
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


@dataclass
class MeetingBounds:
    """Результат local_meeting_bounds (ТЗ Q1 §D).

    Итерируется как (start, end, cutoff); аномалии — отдельным списком
    стабильных кодов, значения при аномалиях не обрезаются молча.
    """

    start: datetime | None
    end: datetime | None
    cutoff: datetime
    anomalies: list[str] = field(default_factory=list)

    def __iter__(self):
        return iter((self.start, self.end, self.cutoff))


def local_meeting_bounds(day: date, start_text: str | None, end_text: str | None) -> MeetingBounds:
    """Границы собрания по локальному времени шапки (ТЗ Q1 §D).

    start/end — время шапки в зоне собрания (meeting_timezone = Europe/Moscow).
    Конец раньше начала — следующий календарный день; техническая граница
    (cutoff) — следующий день 06:00. end позже cutoff -> BOUNDARY_CONFLICT
    (не обрезается молча). end не записан/неразборчив -> MEETING_END_UNKNOWN:
    техническое окно [start, cutoff], но 06:00 концом не считается. Равные
    start/end не означают 24 часа — аномалия. start не записан — сбор с
    технической границы дня, принадлежность не подтверждается (partial).
    """
    anomalies: list[str] = []
    st = parse_clock(start_text) if start_text else None
    if st is None:
        anomalies.append(
            f"MEETING_START_UNKNOWN: unparseable start {start_text!r}"
            if start_text
            else "MEETING_START_UNKNOWN: not recorded"
        )
    start = datetime.combine(day, st, tzinfo=MSK) if st is not None else None

    en = parse_clock(end_text) if end_text else None
    if en is None:
        anomalies.append(
            f"MEETING_END_UNKNOWN: unparseable end {end_text!r}"
            if end_text
            else "MEETING_END_UNKNOWN: not recorded"
        )
    end: datetime | None = None
    if en is not None:
        end = datetime.combine(day, en, tzinfo=MSK)
        if start is None:
            anomalies.append("MEETING_START_UNKNOWN: end parsed but start missing")
        elif end < start:
            end += timedelta(days=1)

    cutoff = datetime.combine(day + timedelta(days=1), time(6, 0), tzinfo=MSK)
    if start is not None and end is not None:
        if end > cutoff:
            anomalies.append("BOUNDARY_CONFLICT: end is after the technical boundary")
        if end == start:
            anomalies.append("MEETING_DURATION_ANOMALY: equal start/end is not a 24h meeting")
        elif end - start > timedelta(hours=10):
            anomalies.append("MEETING_DURATION_ANOMALY: duration > 10h")
    return MeetingBounds(start=start, end=end, cutoff=cutoff, anomalies=anomalies)


def build_boundaries(
    meeting_date: str | None,
    start_time: str | None,
    end_time: str | None,
    *,
    end_recorded: bool,
) -> TimeBoundaries:
    """Построение границ с правилами ТЗ §15.1–15.3 и Q1 §D.

    end_recorded — было ли время окончания фактически записано в шапке
    (пустое поле == не записано).
    """
    b = TimeBoundaries(meeting_date=meeting_date or "", end_known=False)
    if not meeting_date:
        return b
    b.collection_boundary = collection_boundary_for(meeting_date)
    end_text = (end_time or None) if end_recorded else None
    bounds = local_meeting_bounds(date.fromisoformat(meeting_date), start_time or None, end_text)
    b.start = bounds.start
    b.end = bounds.end
    b.end_known = bounds.end is not None
    b.anomalies.extend(bounds.anomalies)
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
