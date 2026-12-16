"""Модели контура опросов (ТЗ §26–28)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class RecipientStatus(StrEnum):
    """Состояния сопоставления и допуска получателя (ТЗ §26.3)."""

    RESOLVED = "resolved"  # подтверждённый получатель
    UNKNOWN_PERSON = "unknown_person"  # имя не сопоставлено
    AMBIGUOUS_PERSON = "ambiguous_person"  # несколько кандидатов
    NOT_REGISTERED = "not_registered"
    NOT_ADMITTED = "not_admitted"  # PENDING/архивирован
    DM_UNAVAILABLE = "dm_unavailable"  # нет Telegram ID
    CONFLICTING_ASSIGNMENT = "conflicting_assignment"  # источники расходятся


class AnswerState(StrEnum):
    """Состояние ответа исполнителя (ТЗ §28)."""

    ANSWERED = "answered"
    PARTIALLY_ANSWERED = "partially_answered"
    NO_RESPONSE = "no_response"


class DeliveryState(StrEnum):
    """Состояние доставки опроса (не смешивается с ответом, ТЗ §28)."""

    DELIVERED = "delivered"
    NOT_DELIVERED = "not_delivered"
    NOT_PLANNED = "not_planned"  # черновик без подтверждённого получателя


@dataclass
class PersonRef:
    """Ссылка на человека: имя из источника либо реестр."""

    raw_name: str | None = None  # дословное значение стикера/назначения
    member_tg_id: int | None = None  # из реестра; None = не сопоставлен
    member_display_name: str | None = None
    status: RecipientStatus = RecipientStatus.UNKNOWN_PERSON
    candidates: list[str] = field(default_factory=list)  # при неоднозначности
    conflict_note: str | None = None


@dataclass
class AssigneeSource:
    """Свидетельство назначения (ТЗ §25.3): стикер и/или assignedUserIds."""

    sticker_names: list[str] = field(default_factory=list)  # дословные имена из стикера
    assigned_user_ids: list[str] = field(default_factory=list)  # стандартное поле
    conflict: bool = False
    conflict_detail: str | None = None


@dataclass
class SurveyPlanItem:
    """Задача в плане опроса (ТЗ §27)."""

    task_uuid: str
    public_id: str | None
    title: str
    url: str | None
    column_title: str | None
    assignees: list[PersonRef]
    sources: AssigneeSource
    priority: str | None = None
    deadline: str | None = None


@dataclass
class SurveyPlan:
    """Канонический план персональных опросов (ТЗ §27)."""

    cycle_id: str  # идентификатор будущего цикла опроса
    meeting_date: str | None
    collected_at: str | None
    version: int = 1  # версионирование для защиты от устаревших callback
    items: list[SurveyPlanItem] = field(default_factory=list)
    excluded: list[dict] = field(default_factory=list)  # диагностические причины исключения
    diagnostics: list[dict] = field(default_factory=list)

    def by_recipient(self) -> dict[str, list[SurveyPlanItem]]:
        """Группировка по получателю: один человек — один опрос (ТЗ §27)."""
        out: dict[str, list[SurveyPlanItem]] = {}
        for item in self.items:
            for person in item.assignees:
                key = person.member_display_name or person.raw_name or person.member_tg_id or ""
                out.setdefault(str(key), []).append(item)
        return out


@dataclass
class Response:
    """Ответ исполнителя на задачу (синтетический на этом этапе, ТЗ §28)."""

    task_uuid: str
    person: PersonRef
    state: AnswerState
    comment: str | None = None
    plan_version: int = 1  # проверка устаревших callback
    synthetic: bool = True  # настоящие ответы Telegram на этом этапе не принимаются


@dataclass
class SurveySummary:
    """Сводка к собранию (ТЗ §28.2)."""

    cycle_id: str
    meeting_date: str | None
    rows: list[dict] = field(default_factory=list)
    answered: list[str] = field(default_factory=list)
    partially: list[str] = field(default_factory=list)
    no_response: list[str] = field(default_factory=list)
    not_polled: list[str] = field(default_factory=list)  # не удалось опросить
    # Ответы, не попавшие в строки плана: неизвестная карточка, неизвестное
    # лицо, заменённая версия ответа (§19: ничего не теряется молча, §22).
    unknown_responses: list[dict] = field(default_factory=list)
