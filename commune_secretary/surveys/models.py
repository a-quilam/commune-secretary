"""Модели контура опросов (ТЗ §26–28)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class RecipientStatus(StrEnum):
    """Состояния сопоставления и допуска получателя (ТЗ §26.3).

    RESOLVED фиксирует установленную личность (однозначный устойчивый
    tg_user_id), а не право рассылки: допуск к доставке определяется
    отдельно строгим гейтом ``Assignment.delivery_eligible`` (Q5 §E, Q6 §4.2).
    """

    RESOLVED = "resolved"  # личность установлена (не право доставки)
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
    """Состояние доставки опроса (не смешивается с ответом, ТЗ §28/Q5 §G)."""

    DELIVERED = "delivered"
    PREPARED = "prepared"  # черновик готов; факт доставки не зафиксирован
    FAILED = "failed"
    UNKNOWN = "unknown"
    NOT_DELIVERED = "not_delivered"
    NOT_PLANNED = "not_planned"  # черновик без подтверждённого получателя


class AnswerFact(StrEnum):
    """Ответ получателя (ТЗ Q5 §G): none | partial | complete."""

    NONE = "none"
    PARTIAL = "partial"
    COMPLETE = "complete"


@dataclass(frozen=True)
class PollFacts:
    """Факты одной строки опроса (ТЗ Q5 §G, вход aggregate_recipient)."""

    task_uuid: str
    delivery: str = "not_planned"  # not_planned|prepared|failed|unknown|delivered
    answer: str = "none"  # none|partial|complete
    invalid: bool = False  # ответ без доставки и т.п. — только диагностика


@dataclass(frozen=True)
class IdentitySet:
    """Идентичность назначения (ТЗ Q5 §D).

    ids — подтверждённые Telegram ID; unresolved — имена/uid, не
    сопоставленные с реестром; present — источник получен; complete —
    сведения полны (False = источник прочитан частично, это не «пусто»).
    """

    ids: frozenset[int] = frozenset()
    unresolved: tuple[str, ...] = ()
    present: bool = False
    complete: bool = True

    @property
    def empty(self) -> bool:
        return not self.ids and not self.unresolved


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
class Assignment:
    """Назначение в плане (ТЗ Q5 §E): сырой источник, идентичность, допуск.

    delivery_eligible — отдельное поле: статус resolved И допуск И can_dm is
    True. excluded_reason — причина недоступности адресата:
    DM_UNVERIFIED | DM_UNAVAILABLE | NOT_ADMITTED | UNRESOLVED | AMBIGUOUS |
    CONFLICTING_ASSIGNMENT.
    """

    raw_source: str | None = None  # дословное значение стикера / native uid
    source_kind: str = "sticker"  # sticker | native | merged
    identity_status: str = "unresolved"  # resolved | unresolved | ambiguous | conflict
    identity: IdentitySet | None = None
    tg_user_id: int | None = None
    admitted: bool | None = None
    can_dm: bool | None = None
    delivery_eligible: bool = False
    excluded_reason: str | None = None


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
    # Q5 §E: назначения с полными фактами допуска и причина исключения
    assignments: list[Assignment] = field(default_factory=list)
    selection_code: str | None = None  # код нормативного отбора (§A)
    merge_code: str | None = None  # код слияния источников назначения (§D)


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
    # Q5 §E: провенанс плана. dry_run/actual_delivery фиксируют, что план —
    # черновик: никакой отправки этим контуром не выполняется.
    snapshot_checksum: str | None = None
    roster_version: str | None = None
    rules_version: str = "q5-1"
    dry_run: bool = True
    actual_delivery: bool = False
    status: str = "complete"  # complete | partial (неполный снимок)
    selection_rows: list[dict] = field(default_factory=list)  # решение по каждой карточке
    recipient_index: dict[str, int] = field(default_factory=dict)  # приватная карта: tg id -> №
    unmapped_report: list[dict] = field(default_factory=list)  # несопоставленные назначения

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
