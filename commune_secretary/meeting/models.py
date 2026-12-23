"""Канонические модели собрания и протокола (ТЗ §12, §17, §21).

Исходные данные отделены от интерпретации: каждое производное значение несёт
основание (evidence). Неизвестные значения — явный None. Модель не зависит от
форматов Telegram/HTML/Markdown.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from commune_secretary.yougile.models import BoardEvent, DataSourceKind

# ==== Степень подтверждения принадлежности (ТЗ §17.2) ====


class Membership(StrEnum):
    CONFIRMED = "confirmed"  # достаточные структурированные свидетельства
    AGENDA_ONLY = "agenda_only"  # в повестке, обсуждение не доказано
    UNCERTAIN = "uncertain"  # противоречивые/неполные сведения
    EXCLUDED = "excluded"  # исключена из основного протокола по явной причине


class QuestionOrigin(StrEnum):
    """Происхождение вопроса (ТЗ §18)."""

    OLD = "old"  # старый вопрос (с предыдущих собраний, на исполнении)
    CARRIED = "carried"  # перенесённый вопрос
    NEW = "new"  # новый вопрос данного собрания
    UNKNOWN = "unknown"


class Section(StrEnum):
    """Раздел протокола (ТЗ §21)."""

    OLD_QUESTIONS = "old_questions"
    CARRIED_QUESTIONS = "carried_questions"
    NEW_QUESTIONS = "new_questions"
    DIAGNOSTIC_ONLY = "diagnostic_only"  # не в протоколе; только отчёт


class Completeness(StrEnum):
    """Состояние полноты (ТЗ §21.4)."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    FAILED = "failed"


class Disposition(StrEnum):
    """Итоговое состояние задачи по итогам собрания (ТЗ Q2 §4.1, §5.1).

    Состояние задачи не смешивается с формулировкой решения: это независимая
    ось кандидата. Неизвестно — явный unknown, не догадка.
    """

    COMPLETED = "completed"
    DEFERRED = "deferred"
    IN_PROGRESS = "in_progress"
    WAITING = "waiting"
    FREE = "free"
    DISCUSSED = "discussed"
    UNCHANGED = "unchanged"
    UNKNOWN = "unknown"


@dataclass
class Evidence:
    """Ссылка на доказательство производного значения (ТЗ §12)."""

    kind: str  # 'event' | 'page_field' | 'task_field' | 'description_text' | 'rule'
    reference: str  # id события / имя поля / фрагмент
    detail: str | None = None


@dataclass
class TaskCard:
    """Карточка в контексте собрания: её состояние в разных точках (ТЗ §16.4)."""

    task_uuid: str
    public_id: str | None = None
    title: str | None = None
    description: str | None = None
    exists_now: bool = True  # актуальное существование (удалённые — False)
    created_at: datetime | None = None
    completed: bool | None = None
    archived: bool | None = None
    column_id: str | None = None
    stickers: dict[str, str] = field(default_factory=dict)
    url: str | None = None


@dataclass
class Timeline:
    """Реконструированная история карточки относительно собрания (ТЗ §16.4)."""

    task_uuid: str
    column_before_meeting: str | None = None  # колонка до начала
    column_at_end: str | None = None  # колонка на момент окончания
    column_at_collection: str | None = None  # на момент технической границы сбора
    column_now: str | None = None  # актуальная
    moves_during_meeting: list[BoardEvent] = field(default_factory=list)
    all_events_during: list[BoardEvent] = field(default_factory=list)
    first_seen_in_agenda: datetime | None = None
    # Q2 §4.3: ось существования (создание/удаление) — отдельно от положения
    existed_at_start: bool | None = None
    reconstruction_possible: bool = True
    reconstruction_notes: list[str] = field(default_factory=list)


@dataclass
class Decision:
    """Извлечённое записанное решение (ТЗ §19.2)."""

    text: str  # дословный текст
    source_type: str  # description | comment | page | title
    task_uuid: str | None = None
    task_public_id: str | None = None
    recorded_date: str | None = None  # ДД.ММ или ДД.ММ.ГГГГ как записано
    belongs_to: str = "unknown"  # 'current' | 'historical' | 'unknown'
    evidence: Evidence | None = None
    historical_version_available: bool | None = None
    # Q2 §5.2: класс конкретной записи (не агрегат карточки) и стабильный
    # ключ происхождения записи (событие/версия) для дедупликации по факту
    # записи, а не только по строке
    kind: DecisionKind | None = None
    provenance_key: str | None = None
    reason_codes: list[str] = field(default_factory=list)


class DecisionKind(StrEnum):
    """Тип извлечения (ТЗ §19.2)."""

    CONFIRMED_CURRENT = "confirmed_current_decision"
    CANDIDATE_CURRENT = "candidate_current_decision"
    HISTORICAL = "historical_decision"
    DATE_UNKNOWN = "decision_date_unknown"
    NOT_RECORDED = "decision_not_recorded"
    SOURCE_UNAVAILABLE = "decision_source_unavailable"
    CONFLICTING = "conflicting_evidence"


@dataclass
class Question:
    """Вопрос протокола: карточка + классификация + решения (ТЗ §18, §19, §21.3)."""

    card: TaskCard
    section: Section | None = None
    origin: QuestionOrigin = QuestionOrigin.UNKNOWN
    membership: Membership = Membership.UNCERTAIN
    disposition: Disposition = Disposition.UNKNOWN
    membership_reasons: list[str] = field(default_factory=list)
    classification_reasons: list[str] = field(default_factory=list)
    # Q2 §4.1: причина классификации (стабильный код) и ссылки на доказательства
    reason_code: str | None = None
    evidence_refs: list[str] = field(default_factory=list)
    carried_note: bool = False  # отметка о переносе (ТЗ §18.4)
    decisions: list[Decision] = field(default_factory=list)
    decision_kind: DecisionKind = DecisionKind.NOT_RECORDED
    order_key: tuple = ()
    diagnostics: list[str] = field(default_factory=list)  # коды диагностики


@dataclass
class HeaderPerson:
    name: str  # дословно, без исправлений
    raw_suffix: str | None = None  # например «(?)» — сохраняется


@dataclass
class MeetingHeader:
    """Шапка собрания (ТЗ §12, §14.1)."""

    meeting_date: str | None = None  # YYYY-MM-DD
    title: str | None = None
    host: str | None = None  # ведущий, дословно
    present: list[str] = field(default_factory=list)  # дословные имена
    late: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    start_time: str | None = None  # нормализованное время HH:MM/HH.MM (для вывода/границ)
    end_time: str | None = None
    start_time_raw: str | None = None  # исходное непустое значение дословно (для показа)
    end_time_raw: str | None = None
    # Текстовый хвост после времени («и ремонт») хранится дословно и не
    # истолковывается (не утверждение, что ремонт окончен).
    start_time_note: str | None = None
    end_time_note: str | None = None
    # Состояние поля времени: ok | note | ambiguous | impossible | missing |
    # contradiction. Разные причины не сливаются в одну ошибку формата.
    start_time_state: str = "missing"
    end_time_state: str = "missing"
    present_field_present: bool = False
    late_field_present: bool = False  # различие: поле отсутствует / пустое
    absent_field_present: bool = False
    conflicts: list[str] = field(default_factory=list)  # например ведущий среди отсутствующих
    unknown_blocks: list[dict] = field(default_factory=list)  # нераспознанные блоки шапки


@dataclass
class DutyBlock:
    """Дежурный пункт шапки: исходный порядок и текст сохраняются (ТЗ §14.2)."""

    kind: str  # checklist | table | paragraph | heading | other
    text: str  # исходный текст/разметка
    checked: bool | None = None  # отметка чекбокса, если применимо


@dataclass
class TimeBoundaries:
    """Временные границы собрания (ТЗ §15)."""

    meeting_date: str  # YYYY-MM-DD (дата собрания)
    start: datetime | None = None  # aware MSK
    end: datetime | None = None  # aware MSK; конец после полуночи — следующий день
    end_known: bool = False  # конец записан?
    collection_boundary: datetime | None = None  # техническая верхняя граница (среда 06:00 MSK)
    anomalies: list[str] = field(default_factory=list)


@dataclass
class MeetingModel:
    """Каноническая модель собрания (ТЗ §12)."""

    page_uuid: str
    meeting_date: str | None
    header: MeetingHeader
    duties: list[DutyBlock]
    questions: list[Question]
    boundaries: TimeBoundaries
    completeness: Completeness = Completeness.PARTIAL
    data_origin: str = DataSourceKind.SYNTHETIC.value
    ambiguities: list[str] = field(default_factory=list)  # диагностические коды
    reconstruction_limits: list[str] = field(default_factory=list)
    # Q2 §4.7: три независимые характеристики полноты
    source_complete: bool | None = None  # страницы/истории/метаданные получены
    historical_version: str = "unknown"  # as_of_verified | current_version | unknown

    def question_by_uuid(self, uuid: str) -> Question | None:
        for q in self.questions:
            if q.card.task_uuid == uuid:
                return q
        return None

    def __post_init__(self) -> None:
        """Инвариант §21: разделы в каноническом порядке (старые → перенесённые
        → новые). Порядок — свойство модели, не рендера: любой потребитель
        (диагностика, экспорт) получает канон. Стабильно по order_key внутри
        раздела."""
        from .rendering import SECTION_ORDER  # локальный импорт: избегаем цикла

        rank = {s: i for i, s in enumerate(SECTION_ORDER)}
        unknown = len(rank)
        self.questions.sort(
            key=lambda q: (
                rank.get(q.section, unknown) if q.section is not None else unknown,
                q.order_key,
            )
        )


@dataclass
class ProtocolDoc:
    """Канонический протокол (ТЗ §21): одна модель — несколько рендеров."""

    meeting: MeetingModel
    generated_from_version: str
    strict_text_built: bool = True
    warnings: list[str] = field(default_factory=list)
