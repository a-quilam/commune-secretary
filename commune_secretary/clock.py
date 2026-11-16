"""Единый источник времени.

Правило проекта: НИКАКОЙ код не вызывает datetime.now() напрямую.
Всё время берётся из инжектируемого Clock, чтобы тесты могли замораживать
время и двигать его виртуально.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Europe/Moscow"

# Границы недельного цикла (время MSK). Значения BELOW читаются в compute_cycle
# через SESSION_START_TIME/SESSION_END_OFFSET_MIN; остальные зафиксированы
# комментариями к формулам (reminder = start+8ч = ср 06:00, analysis/deadline
# производны от end), менять их нужно вместе с формулами и тестами A-группы.
SESSION_START_WD = 1  # вторник
SESSION_START_TIME = (22, 0)  # 22:00
SESSION_END_OFFSET_MIN = 30  # конец: следующий вторник 21:30 = старт + 7д - 30мин
SESSION_END_TIME = (21, 30)  # дедлайн = конец цикла (см. CycleBounds.deadline)
REMINDER_WD = 2  # среда
REMINDER_TIME = (6, 0)  # = start + 8ч (формула в compute_cycle)
ANALYSIS_WD = 1  # вторник
ANALYSIS_TIME = (12, 0)  # = end - 9ч30м (формула в compute_cycle)
# Узкое техническое окно анализа: планировщик тикает раз в минуту, поэтому
# 5 минут гарантированно накрывают дрейф тика. Единственная попытка анализа
# за недельную сессию допустима ТОЛЬКО в этом окне (вт 12:00 МСК + 5 мин);
# догоняющие запуски в другие часы запрещены.
ANALYSIS_WINDOW_MIN = 5
DEADLINE_WD = 1
DEADLINE_TIME = (21, 30)


class Clock:
    """Интерфейс часов."""

    def now(self) -> datetime:
        """Текущий момент, aware UTC."""
        raise NotImplementedError

    def moscow_now(self) -> datetime:
        return self.now().astimezone(ZoneInfo(DEFAULT_TZ))


class SystemClock(Clock):
    """Реальные часы (только продакшн)."""

    def now(self) -> datetime:
        return datetime.now(tz=UTC)


@dataclass
class FakeClock(Clock):
    """Замороженные/управляемые часы для тестов и симуляций."""

    _now: datetime
    tz_name: str = DEFAULT_TZ

    def __init__(self, start: datetime | None = None):
        if start is None:
            start = datetime(2026, 1, 1, 0, 0, tzinfo=ZoneInfo(DEFAULT_TZ))
        self.set(start)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo(self.tz_name))
        self._now = value.astimezone(UTC)

    def advance(self, **kwargs) -> None:
        self._now = self._now + timedelta(**kwargs)

    def set_msk(
        self, weekday: int, hour: int, minute: int = 0, second: int = 0, weeks_ahead: int = 0
    ) -> datetime:
        """Поставить часы на ближайший указанный день недели в MSK.

        Если сегодня уже этот день недели и время прошло — берём следующую неделю.
        Возвращает установленное MSK-время.
        """
        cur = self.moscow_now()
        days = (weekday - cur.weekday()) % 7
        cand = cur + timedelta(days=days, weeks=weeks_ahead)
        cand = cand.replace(hour=hour, minute=minute, second=second, microsecond=0)
        if cand <= cur:
            cand += timedelta(days=7)
        self.set(cand)
        return cand


def tz_of(name: str = DEFAULT_TZ) -> ZoneInfo:
    return ZoneInfo(name)


def msk(year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    """Aware datetime в Europe/Moscow."""
    return datetime(year, month, day, hour, minute, second, tzinfo=ZoneInfo(DEFAULT_TZ))


def next_weekly(now_msk: datetime, weekday: int, hour: int, minute: int) -> datetime:
    """Ближайший строгий будущий момент (weekday, hh:mm) в MSK."""
    cand = now_msk.replace(hour=hour, minute=minute, second=0, microsecond=0)
    days = (weekday - cand.weekday()) % 7
    cand = cand + timedelta(days=days)
    if cand <= now_msk:
        cand += timedelta(days=7)
    return cand


@dataclass(frozen=True)
class CycleBounds:
    """Границы недельного цикла (aware UTC)."""

    start: datetime  # вторник 22:00 MSK
    end: datetime  # следующий вторник 21:30 MSK
    reminder_at: datetime  # среда 06:00
    analysis_at: datetime  # следующий вторник 12:00
    deadline: datetime  # следующий вторник 21:30 (= end)
    analysis_window_end: datetime  # вт 12:00 + ANALYSIS_WINDOW (верхняя граница окна)

    def contains(self, now: datetime) -> bool:
        return self.start <= now < self.end

    def gap_after_deadline(self, now: datetime) -> bool:
        """Окно между дедлайном и стартом следующего цикла (вторник 21:30–22:00)."""
        return self.end <= now < self.end + timedelta(minutes=30)


def compute_cycle(now: datetime, tz_name: str = DEFAULT_TZ) -> CycleBounds:
    """Вычислить границы цикла, содержащего момент now.

    Цикл привязан к вторнику 22:00 MSK и длится до следующего вторника 21:30 MSK.
    Параметр tz_name оставлен для совместимости API, но на результат не влияет:
    расписание по спецификации закреплено за Europe/Moscow, поэтому один и тот же
    момент из любой таймзоны даёт одинаковые границы (проверяется тестом A13).
    Наивный datetime (без tzinfo) отвергается: иначе границы зависели бы от
    таймзоны процесса.
    """
    if now.tzinfo is None:
        raise ValueError("compute_cycle: ожидается aware datetime (с tzinfo), получен наивный")
    msk_now = now.astimezone(tz_of(DEFAULT_TZ))
    # ближайший вторник 22:00, который мог бы быть стартом текущего цикла
    anchor = msk_now.replace(
        hour=SESSION_START_TIME[0], minute=SESSION_START_TIME[1], second=0, microsecond=0
    )
    days = (SESSION_START_WD - anchor.weekday()) % 7
    anchor = anchor + timedelta(days=days)
    if anchor > msk_now:  # вторник до 22:00: текущий цикл начался неделю назад
        anchor -= timedelta(days=7)
    start = anchor
    end = start + timedelta(days=7) - timedelta(minutes=SESSION_END_OFFSET_MIN)
    reminder = start + timedelta(hours=8)  # ср 06:00 = вт 22:00 + 8ч
    analysis = end - timedelta(hours=9, minutes=30)  # вт 12:00 = вт 21:30 - 9.5ч
    if reminder.tzinfo is None:  # pragma: no cover
        raise AssertionError
    return CycleBounds(
        start=start.astimezone(UTC),
        end=end.astimezone(UTC),
        reminder_at=reminder.astimezone(UTC),
        analysis_at=analysis.astimezone(UTC),
        deadline=end.astimezone(UTC),
        analysis_window_end=(analysis + timedelta(minutes=ANALYSIS_WINDOW_MIN)).astimezone(UTC),
    )


def fmt_msk(dt: datetime) -> str:
    """Человекочитаемое время в MSK."""
    return dt.astimezone(ZoneInfo(DEFAULT_TZ)).strftime("%d.%m %H:%M")


def is_before(now: datetime, deadline: datetime) -> bool:
    """Строгая граница: равно дедлайну — уже поздно."""
    return now < deadline
