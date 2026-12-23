"""Нормализованные модели данных YouGile (ТЗ §10, §16.1).

Типизированные структуры передаются между этапами конвейера; сырые ответы
источника сохраняются отдельно (raw) и не интерпретируются здесь. Отсутствующие
данные — явный None (никогда не подменяются значениями по умолчанию, ТЗ §12).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class EventType(StrEnum):
    """Нормализованные типы событий истории доски/карточки (ТЗ §16.1)."""

    TASK_CREATED = "task_created"
    TASK_RENAMED = "task_renamed"
    TASK_MOVED = "task_moved"
    TASK_ASSIGNEES_CHANGED = "task_assignees_changed"
    TASK_STICKER_CHANGED = "task_sticker_changed"
    TASK_DEADLINE_CHANGED = "task_deadline_changed"
    TASK_COMPLETED = "task_completed"
    TASK_UNCOMPLETED = "task_uncompleted"
    TASK_ARCHIVED = "task_archived"
    TASK_RESTORED = "task_restored"
    TASK_DELETED = "task_deleted"
    TASK_DESCRIPTION_CHANGED = "task_description_changed"
    TASK_COMMENT_ADDED = "task_comment_added"
    UNKNOWN = "unknown"


class DataSourceKind(StrEnum):
    """Маркировка происхождения данных (ТЗ §11.1) — обязательна в снимках."""

    REAL_YOUGILE = "real_yougile"  # реальный ответ YouGile
    NORMALIZED_REAL = "normalized_real"  # нормализованное представление реального
    RECONSTRUCTED_FIXTURE = "reconstructed_fixture"  # фикстура на основе известных фактов
    SYNTHETIC = "synthetic"  # синтетический тестовый пример


@dataclass
class RawEvent:
    """Сырое событие источника до нормализации."""

    event_id: str | None
    timestamp: datetime | None  # aware UTC
    payload: dict  # исходный ответ источника (без секретов)
    source_op: str  # какая операция источника вернула событие


@dataclass
class BoardEvent:
    """Нормализованное событие истории (ТЗ §16.1).

    Неизвестные поля — None; вымышленные значения запрещены.
    """

    event_id: str | None = None
    timestamp: datetime | None = None  # aware UTC (время фиксации в системе)
    task_uuid: str | None = None
    task_public_id: str | None = None  # человекочитаемый RNDM-XXX
    event_type: EventType = EventType.UNKNOWN
    previous_column_id: str | None = None
    new_column_id: str | None = None
    previous_value: str | None = (
        None  # универсальное прежнее значение (стикер/исполнители/название)
    )
    new_value: str | None = None
    source: str | None = None  # происхождение события (имя операции/адаптера)
    raw_event: dict | None = None
    event_key: str | None = None  # стабильный ключ дедупликации (event_dedupe_key)
    # диагностический код разбора времени (Q1 §A): EVENT_TIME_CONFLICT и др.
    diagnostic_code: str | None = None
    # Мандат 0.2.5: для changeType=message changedObjectId = 'taskUUID:ts';
    # ID сообщения и timestamp сообщения хранятся отдельно от UUID карточки.
    message_id: str | None = None
    message_timestamp_ms: int | None = None
    # UUID стикера для changeType=text/string (стикер автора не меняет
    # ответственного: event_type остаётся TASK_STICKER_CHANGED).
    sticker_uuid: str | None = None

    def sort_key(self) -> tuple:
        """Стабильная сортировка: время фиксации, затем event_id, затем тип.

        События с одинаковыми timestamps получают детерминированный порядок
        (инвариант 6 ТЗ §31.12: перестановка входных событий с той же
        фактической хронологией не меняет результат реконструкции).

        При равных (ts, event_id, type) порядок доопределяется содержанием
        (previous/new column), чтобы кортеж был полностью упорядочивающим:
        иначе порядок решал бы вход, а не хронология (см. resolve_same_ts).
        """
        ts = self.timestamp.timestamp() if self.timestamp is not None else float("inf")
        return (
            ts,
            self.event_id or "",
            str(self.event_type),
            self.previous_column_id or "",
            self.new_column_id or "",
        )


@dataclass
class Task:
    """Карточка YouGile: состояние на момент получения (ТЗ §8.5, §25.3).

    Различные свойства не смешиваются: колонка, стикеры, выполненность,
    архивность, происхождение — независимые поля. Противоречия сохраняются
    и диагностируются, не исправляются.
    """

    uuid: str
    public_id: str | None = None  # RNDM-XXX
    title: str | None = None
    description: str | None = None  # дословный текст (разметка сохраняется)
    column_id: str | None = None
    completed: bool | None = None
    archived: bool | None = None
    deleted: bool = False
    assignee_user_ids: tuple[str, ...] = ()  # стандартное поле assignedUserIds
    stickers: dict[str, str] = field(default_factory=dict)  # uuid стикера -> значение
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None  # из completeAt (реальная форма)
    url: str | None = None  # только достоверно построенная ссылка
    raw: dict | None = None  # сырой ответ источника

    def sticker_value(self, sticker_uuid: str) -> str | None:
        return self.stickers.get(sticker_uuid)

    def sticker_values_multi(self, sticker_uuid: str) -> list[str]:
        """Значение стикера, разбитое по подтверждённому разделителю «+» (ТЗ §25.4).

        Внешние пробелы снимаются; пустые элементы отбрасываются; сам текст
        не интерпретируется.
        """
        v = self.stickers.get(sticker_uuid)
        if v is None:
            return []
        return [part.strip() for part in v.split("+") if part.strip()]


@dataclass
class MeetingPage:
    """Страница шапки собрания (доска знаний «Шапка», ТЗ §13, §14)."""

    page_uuid: str
    title: str | None = None  # например «Собрание 15.12.2026»
    content_markdown: str | None = None  # дословное содержимое (Markdown+HTML)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    raw: dict | None = None


@dataclass
class StickerDefinition:
    """Определение стикера источника (для сверки конфигурации, ТЗ §8.4)."""

    uuid: str
    title: str
    values: tuple[str, ...] = ()


@dataclass
class CardCoverage:
    """Per-card/per-field покрытие источника (мандат 0.2.5).

    Заменяет глобальный coverage_complete: каждая карточка доказывает
    полноту собственных полей. errors — стабильные коды (не тексты исключений):
    card_unavailable, card_response_invalid, card_scope_mismatch, card_id_mismatch,
    description_unavailable, chat_unavailable, chat_pagination_incomplete,
    chat_total_invalid, chat_total_mismatch, chat_messages_invalid,
    chat_messages_missing, chat_cursor_repeated, chat_page_repeated,
    message_duplicate_conflict, history_unavailable, history_pagination_incomplete,
    history_empty_response, interval_not_requested, event_time_unverified,
    event_outside_interval.
    """

    card_uuid: str = ""
    card_fetched: bool = False
    history_fetched: bool = False
    interval_covered: bool = False
    description_available: bool = False
    chat_available: bool = False
    header_version_available: bool = False
    errors: list[str] = field(default_factory=list)


@dataclass
class CardData:
    """Результат чтения одной карточки с per-field покрытием (мандат 0.2.5).

    messages — сырые сообщения get_task_data в хронологическом порядке
    (старшие→новые), без дублей; events — нормализованные события истории;
    raw_card_pages/raw_history_pages/raw_events — сырые ответы и события ДО
    нормализации (сохраняются отдельно и не перезаписываются).
    """

    card_uuid: str
    task: Task | None = None
    messages: list[dict] = field(default_factory=list)
    events: list[BoardEvent] = field(default_factory=list)
    coverage: CardCoverage = field(default_factory=lambda: CardCoverage())
    raw_card_pages: list[dict] = field(default_factory=list)
    raw_history_pages: list[dict] = field(default_factory=list)
    raw_events: list[dict] = field(default_factory=list)
