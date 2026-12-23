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


# ==== Исторический срез поля (ТЗ Q2 §4.3) ====


@dataclass
class HistoricalValue:
    """Результат rewind_field: значение поля в прошлом с доказательностью.

    proven=False — значение не доказано (конфликт цепочки или неполный
    охват истории); reason — стабильный код основания.
    """

    value: object | None = None
    proven: bool = False
    reason: str = "HISTORY_COVERAGE_UNKNOWN"


def event_chain_key(ev) -> tuple:
    """Порядок событий цепочки (ТЗ Q2 §4.3): абсолютное время, затем
    подтверждённый порядковый id при наличии, затем стабильный технический
    ключ (event_dedupe_key — исправления 6566a76 сохранены).

    Технический ключ различает дубликаты, но истинную последовательность
    неразличимых по времени переходов не доказывает — rewind_field это учитывает.
    """
    from commune_secretary.yougile.source import event_dedupe_key

    ts = ev.timestamp.timestamp() if ev.timestamp is not None else float("inf")
    ordinal = ev.event_id or ""  # подтверждённый порядковый id источника
    try:
        dedupe = event_dedupe_key(ev)
    except Exception:  # noqa: BLE001 - несериализуемый raw: стабильный резерв
        dedupe = ev.event_key or ordinal
    return (ts, ordinal, dedupe)


def rewind_field(
    current,
    transitions,
    cut,
    captured_at=None,
    coverage_complete: bool = True,
    value_of=None,
) -> HistoricalValue:
    """Значение поля на момент `cut` по цепочке переходов (ТЗ Q2 §4.3).

    - строго ``t < cut`` для среза (start-ε и любые прошлые точки);
    - охват истории неполный → HISTORY_COVERAGE_UNKNOWN (не угадываем);
    - два неразличимых по времени перехода без порядкового id и с разными
      значениями → HISTORY_CHAIN_CONFLICT (технический ключ — не доказательство
      истинного порядка);
    - доказанное создание (add) позже cut → объект ещё не существовал;
    - успех → REWIND_VERIFIED (последний переход до cut, либо
      previous-значение первого перехода после cut, либо отсутствие
      изменений между cut и captured_at при полном охвате).
    """
    if value_of is None:

        def value_of(ev):  # noqa: F811 - локальное значение по умолчанию
            return ev.new_column_id or ev.new_value

    if not coverage_complete or cut is None:
        return HistoricalValue(None, False, "HISTORY_COVERAGE_UNKNOWN")

    from commune_secretary.yougile.models import EventType

    # rewind идёт только по перемещениям колонки: rename/done/стикеры/прочие
    # события не являются переходами поля и не должны портить восстановление.
    timed = [
        t
        for t in transitions
        if t.timestamp is not None and t.event_type is EventType.TASK_MOVED
    ]
    created_after = sorted(
        [
            t
            for t in transitions
            if t.timestamp is not None
            and t.event_type is EventType.TASK_CREATED
            and t.timestamp >= cut
            and (captured_at is None or t.timestamp <= captured_at)
        ],
        key=event_chain_key,
    )
    ordered = sorted(timed, key=event_chain_key)

    def _value_key(ev):
        val = value_of(ev)
        return val

    def _chain_order(same: list) -> list | None:
        """Упорядочить переходы с одной меткой по цепочке from→to.

        Возвращает None, если цепочка неоднозначна/разорвана либо у событий
        нет подтверждённого порядкового id (одинаковая метка без id —
        неразличимые переходы, технический ключ не доказывает порядок).
        """
        if len(same) > 1 and any(e.event_id is None for e in same):
            return None
        remain = sorted(same, key=event_chain_key)
        out: list = []
        while remain:
            if not out:
                to_vals = {_value_key(e) for e in remain if _value_key(e) is not None}
                heads = [
                    e
                    for e in remain
                    if e.previous_column_id is None
                    or e.previous_column_id not in to_vals
                ]
                nxt = heads[0] if heads else remain[0]
            else:
                current = out[-1].new_column_id
                nxt = next(
                    (e for e in remain if e.previous_column_id == current),
                    None,
                )
                if nxt is None:
                    return None
            out.append(nxt)
            remain.remove(nxt)
        for prev_ev, ev in zip(out, out[1:], strict=False):
            if (
                ev.previous_column_id is not None
                and prev_ev.new_column_id is not None
                and ev.previous_column_id != prev_ev.new_column_id
            ):
                return None
        return out

    by_ts: dict[float, list] = {}
    for ev in ordered:
        by_ts.setdefault(ev.timestamp.timestamp(), []).append(ev)
    reordered: list = []
    for ts_key in sorted(by_ts):
        same = by_ts[ts_key]
        if len(same) == 1:
            reordered.extend(same)
            continue
        chain = _chain_order(same)
        if chain is not None:
            reordered.extend(chain)
            continue
        values = {_value_key(e) for e in same}
        has_ids = all(e.event_id for e in same)
        if not has_ids and (len(values - {None}) > 1 or (len(values) > 1 and None not in values)):
            return HistoricalValue(None, False, "HISTORY_CHAIN_CONFLICT")
        reordered.extend(same)  # детерминированный порядок по event_chain_key
    ordered = reordered

    before = [ev for ev in ordered if ev.timestamp < cut and _value_key(ev) is not None]
    if before:
        return HistoricalValue(_value_key(before[-1]), True, "REWIND_VERIFIED")

    if created_after:
        # доказанный add после cut: объект ещё не существовал (проверяется
        # раньше after-move, иначе first.previous_column_id вернул бы колонку
        # карточки, которой на момент cut ещё не было)
        return HistoricalValue(None, True, "OBJECT_NOT_EXISTING_AT_CUT")

    after = [
        ev
        for ev in ordered
        if ev.timestamp >= cut and (captured_at is None or ev.timestamp <= captured_at)
    ]
    if after:
        first = after[0]
        prev = first.previous_column_id or first.previous_value
        if prev is not None:
            return HistoricalValue(prev, True, "REWIND_VERIFIED")
        return HistoricalValue(None, False, "HISTORY_COVERAGE_UNKNOWN")
    # между cut и captured_at переходов нет: при полном охвате значение = текущее
    return HistoricalValue(current, True, "REWIND_VERIFIED")
