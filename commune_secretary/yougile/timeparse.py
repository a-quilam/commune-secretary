"""Чистые функции разбора времени YouGile (ТЗ Q1 §A).

Три вида времени разделены и не смешиваются:
1) локальное время шапки собрания («Начало 21:52») — зона собрания
   (meeting_timezone), см. meeting.header.page_date/parse_clock и
   meeting.timeline.local_meeting_bounds;
2) абсолютные события YouGile: числовой ``timestamp`` (миллисекунды UTC,
   авторитетный) и ``dateTime`` ISO с явным смещением — :func:`event_time`;
3) naive-метаданные API (``createdAt``/``completeAt``/``updatedAt``): зона
   представления API неизвестна по умолчанию — :func:`parse_api_datetime`;
   без подтверждённой зоны возвращается None, а не догадка UTC/MSK.

Функции чистые: не зависят от TZ процесса (никаких fromtimestamp/localtime)
и не используют текущее время.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

# Диагностические коды (стабильные; попадают в события/снимки/отчёты)
EVENT_TIME_CONFLICT = "EVENT_TIME_CONFLICT"
NAIVE_SOURCE_TIME_UNVERIFIED = "SOURCE_NAIVE_TIME_UNVERIFIED"
NAIVE_SOURCE_TIME_AMBIGUOUS = "SOURCE_NAIVE_TIME_AMBIGUOUS"

# Версия алгоритма разбора времени для метаданных снимка (ТЗ Q1 §C)
TIME_ALGORITHM_VERSION = "q1-1"

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


# Зона naive-метаданных страниц/шапки собрания YouGile (мандат 0.2.5):
# YouGile отдаёт ISO с offset; если штамп всё же naive — это Europe/Moscow,
# НЕ UTC. Единый парсер используется list_meeting_pages и get_meeting_page.
MEETING_TIMEZONE = "Europe/Moscow"
MEETING_DATETIME_INVALID = "meeting_datetime_invalid"


def parse_meeting_datetime(raw: Any) -> tuple[datetime | None, str | None]:
    """Единый верифицированный разбор createdAt/updatedAt страниц собрания.

    Naive-штамп интерпретируется как Europe/Moscow (fold=0 с проверкой
    DST/round-trip); aware-штамп сохраняет момент времени (приводится к UTC).
    Возвращает (tz-aware datetime | None, диагностический код | None).
    """
    dt, code = parse_api_datetime(raw, verified_tz=MEETING_TIMEZONE)
    if dt is None and code is None and raw is not None and str(raw).strip():
        code = MEETING_DATETIME_INVALID
    return dt, code


def _from_iso(value: str) -> tuple[datetime | None, bool]:
    """ISO-строка -> (datetime | None, is_naive). Некорректная -> (None, False)."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, False
    return dt, dt.tzinfo is None


def event_time(raw: dict) -> tuple[datetime | None, str | None]:
    """Абсолютное время события YouGile (ТЗ Q1 §A).

    Приоритет: числовой ``timestamp`` (миллисекунды UTC; считается точно,
    ``datetime(1970,1,1,UTC) + timedelta(milliseconds=ts)``, без деления через
    float; при переполнении — fallback на ``dateTime``) над ``dateTime`` с
    явным смещением. Если оба есть и расходятся более чем на 2 секунды —
    берётся timestamp и возвращается код EVENT_TIME_CONFLICT. Naive dateTime
    зону не угадывает -> None. Произвольное число не интерпретируется как
    секунды угадыванием (старые документированные форматы — ISO-строка в
    ``timestamp`` — разбираются отдельной веткой).

    Возвращает (aware datetime | None, диагностический код | None).
    """
    if not isinstance(raw, dict):
        return None, None
    ts = raw.get("timestamp")
    if isinstance(ts, bool):
        ts = None  # bool не считается timestamp
    dt_ts: datetime | None = None
    if isinstance(ts, int):
        try:
            dt_ts = _EPOCH + timedelta(milliseconds=ts)
        except (OverflowError, ValueError, OSError):
            dt_ts = None  # переполнение: fallback на dateTime ниже
    elif isinstance(ts, datetime):
        dt_ts = ts if ts.tzinfo is not None else None  # naive datetime не угадывается
    elif isinstance(ts, str) and ts.strip():
        # документированный старый формат: ISO-строка с offset в поле timestamp
        parsed, naive = _from_iso(ts)
        dt_ts = None if naive else parsed  # naive строку не угадываем

    dt_field: datetime | None = None
    value = raw.get("dateTime")
    if isinstance(value, str) and value.strip():
        parsed, naive = _from_iso(value)
        if naive:
            if dt_ts is None:
                return None, NAIVE_SOURCE_TIME_UNVERIFIED  # зону не угадываем
        elif parsed is not None:
            dt_field = parsed

    if dt_ts is not None:
        if dt_field is not None and abs((dt_field - dt_ts).total_seconds()) > 2:
            return dt_ts, EVENT_TIME_CONFLICT
        return dt_ts, None
    if dt_field is not None:
        return dt_field, None
    return None, None


def parse_api_datetime(
    raw: Any, verified_tz: str | None = None
) -> tuple[datetime | None, str | None]:
    """Naive-метаданные API (createdAt/completeAt/updatedAt), ТЗ Q1 §A.

    Naive-строка без подтверждённой зоны -> (None, SOURCE_NAIVE_TIME_UNVERIFIED):
    зона представления API не угадывается (не UTC и не MSK по умолчанию).
    С ``verified_tz`` (IANA-имя, фиксированное смещение или готовый tzinfo)
    проверяются DST-двусмысленность/несуществующее время (fold=0 vs fold=1)
    и round-trip; сомнительное локальное время ->
    (None, SOURCE_NAIVE_TIME_AMBIGUOUS).
    Aware-строка -> astimezone(UTC). Некорректная дата -> (None, None).

    Возвращает (datetime | None, диагностический код | None).
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, None
    if isinstance(raw, datetime):
        if raw.tzinfo is not None:
            return raw.astimezone(UTC), None
        value = raw.isoformat()
    else:
        value = str(raw).strip()
    dt, naive = _from_iso(value)
    if dt is None:
        return None, None  # некорректная дата
    if not naive:
        return dt.astimezone(UTC), None
    if not verified_tz:
        return None, NAIVE_SOURCE_TIME_UNVERIFIED
    from .source import _resolve_tz  # локальный импорт: разрывает цикл импортов

    tz = verified_tz if hasattr(verified_tz, "utcoffset") else _resolve_tz(verified_tz)
    if tz is None:
        return None, NAIVE_SOURCE_TIME_UNVERIFIED
    fold0 = dt.replace(tzinfo=tz, fold=0)
    fold1 = dt.replace(tzinfo=tz, fold=1)
    if fold0.utcoffset() != fold1.utcoffset():
        return None, NAIVE_SOURCE_TIME_AMBIGUOUS
    if fold0.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != dt:
        return None, NAIVE_SOURCE_TIME_AMBIGUOUS
    return fold0, None
