"""Детерминированный классификатор вопросов (ТЗ §18, Q2 §4.1–4.5).

Три независимые характеристики кандидата: origin, membership, disposition
(ТЗ Q2 §4.1) — плюс reason_code и evidence_refs. Тематическая классификация
естественного языка запрещена; тематические стикеры не обязательны.
Классификация — по доказанному происхождению, предшествующей истории и
событиям собрания, никогда по одному конечному columnId (ТЗ §18.5).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from commune_secretary.yougile.config import (
    COL_DISCUSSED,
    COL_DONE,
    COL_FREE_TASKS,
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
    COL_WAITING,
    YouGileConfig,
)
from commune_secretary.yougile.models import BoardEvent, EventType
from commune_secretary.yougile.source import event_dedupe_key

from .models import (
    Disposition,
    Membership,
    QuestionOrigin,
    Section,
    TaskCard,
    Timeline,
)
from .reconstruction import CANDIDATE_COLUMNS_BEFORE, Reconstruction

# Существенные для принадлежности действия (ТЗ Q2 §4.4): перемещение,
# завершение/переоткрытие, изменение назначения/статуса, правка описания.
# Переименование, первичное заполнение стикера автора, массовая разметка,
# файлы и само создание обсуждение не доказывают.
MEMBERSHIP_EVENT_TYPES = (
    EventType.TASK_MOVED,
    EventType.TASK_COMPLETED,
    EventType.TASK_UNCOMPLETED,
    EventType.TASK_ASSIGNEES_CHANGED,
    EventType.TASK_DESCRIPTION_CHANGED,
)

# Существенные действия окна для технического порядка (ТЗ Q2 §4.6)
SUBSTANTIVE_EVENT_TYPES = MEMBERSHIP_EVENT_TYPES + (
    EventType.TASK_CREATED,
    EventType.TASK_DELETED,
    EventType.TASK_RESTORED,
)

_MOVE_DISPOSITION = {
    COL_DONE: Disposition.COMPLETED,
    COL_TRANSFER: Disposition.DEFERRED,
    COL_IN_WORK: Disposition.IN_PROGRESS,
    COL_WAITING: Disposition.WAITING,
    COL_FREE_TASKS: Disposition.FREE,
    COL_DISCUSSED: Disposition.DISCUSSED,
}


@dataclass
class OriginEvidence:
    """Доказательства происхождения (ТЗ Q2 §4.5).

    prior_disposition: True — до собрания вопрос уже был поручением/рассмотрен;
    False — доказанное полное отсутствие событий до собрания; None — история
    неполна (не путать с False).
    """

    carried_before: bool = False
    old_before: bool = False
    created_in_meeting: bool = False
    new_column_at_start: bool = False
    prior_disposition: bool | None = None
    conflict: bool = False


def classify_origin(e: OriginEvidence) -> tuple[QuestionOrigin, str]:
    """Нормативный код происхождения (ТЗ Q2 §4.5)."""
    if e.conflict or (e.carried_before and e.old_before):
        return QuestionOrigin.UNKNOWN, "ORIGIN_EVIDENCE_CONFLICT"
    if e.carried_before:
        return QuestionOrigin.CARRIED, "CARRY_BEFORE_MEETING"
    if e.old_before:
        return QuestionOrigin.OLD, "PRIOR_TASK_OR_DECISION"
    if e.created_in_meeting:
        if e.prior_disposition:
            return QuestionOrigin.UNKNOWN, "ORIGIN_EVIDENCE_CONFLICT"
        return QuestionOrigin.NEW, "CREATED_IN_MEETING"
    if (
        e.new_column_at_start
        and e.prior_disposition is False
        and not e.carried_before
        and not e.old_before
    ):
        return QuestionOrigin.NEW, "PENDING_NEW_AGENDA"
    return QuestionOrigin.UNKNOWN, "ORIGIN_NOT_PROVEN"


@dataclass
class ClassifiedCard:
    """Результат классификации одной карточки."""

    card: TaskCard
    timeline: Timeline
    origin: QuestionOrigin = QuestionOrigin.UNKNOWN
    membership: Membership = Membership.UNCERTAIN
    disposition: Disposition = Disposition.UNKNOWN
    section: Section | None = None
    carried_note: bool = False
    inclusion_reasons: list[str] = field(default_factory=list)
    membership_reasons: list[str] = field(default_factory=list)
    exclusion_reason: str | None = None
    classification_reasons: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    # отдельно фиксируем факты без утверждений об обсуждении (ТЗ §17.3)
    was_in_agenda: bool | None = None
    transfer_registered: bool = False
    change_registered: bool = False
    discussion_unknown: bool = True
    # Q2 §4.1: причина классификации и ссылки на доказательства
    reason_code: str | None = None
    evidence_refs: list[str] = field(default_factory=list)

    def add_evidence(self, ev: BoardEvent | None) -> None:
        if ev is None:
            return
        ref = ev.event_id or event_dedupe_key(ev)
        if ref not in self.evidence_refs:
            self.evidence_refs.append(ref)


def _event_board_id(ev: BoardEvent) -> str | None:
    """Доска события, если источник её записал (raw сохраняется дословно)."""
    raw = ev.raw_event if isinstance(ev.raw_event, dict) else {}
    for key in ("boardId", "board_id", "boardUuid", "board_uuid"):
        v = raw.get(key)
        if isinstance(v, str) and v:
            return v
    return None


class Classifier:
    """Классификация кандидатов по правилам ТЗ §18 и Q2 §4.4–4.5."""

    def __init__(self, recon: Reconstruction):
        self.recon = recon
        self.config: YouGileConfig = recon.config

    def _agenda_column(self, task_uuid: str) -> str | None:
        """Колонка карточки в срезе повестки на момент сбора (Q2 §4.2)."""
        info = self.recon.inp.agenda_at_start.get(task_uuid)
        if isinstance(info, dict):
            return info.get("column_id") or info.get("column")
        return None

    def _first_ever_agenda_appearance(
        self, task_uuid: str, histories: dict[str, list[BoardEvent]]
    ) -> datetime | None:
        """Первое подтверждённое попадание в «Новые вопросы»/«Перенос»."""
        events = [
            e
            for e in histories.get(task_uuid, [])
            if e.timestamp is not None
            and e.event_type is EventType.TASK_MOVED
            and e.new_column_id in (COL_NEW_QUESTIONS, COL_TRANSFER)
        ]
        if not events:
            return None
        events.sort(key=BoardEvent.sort_key)
        return events[0].timestamp

    # ==== Три независимые оси (ТЗ Q2 §4.1) ====

    def _origin_evidence(
        self,
        card: TaskCard,
        timeline: Timeline,
        histories: dict[str, list[BoardEvent]],
        *,
        created_during: bool,
        deleted_during: bool,
        moves: list[BoardEvent],
    ) -> tuple[OriginEvidence, list[BoardEvent]]:
        """Сбор доказательств происхождения из исторического среза (§4.5)."""
        start = self.recon.interval_start
        history = histories.get(card.task_uuid, [])
        col_before = timeline.column_before_meeting

        prior_moves_transfer = [
            ev
            for ev in history
            if ev.timestamp is not None
            and start is not None
            and ev.timestamp < start
            and ev.event_type is EventType.TASK_MOVED
            and ev.new_column_id == COL_TRANSFER
        ]
        carried_before = bool(
            prior_moves_transfer
            or col_before == COL_TRANSFER
        )
        # Размещение в повестке («Новые вопросы»/«Перенос») до собрания — не
        # содержательное действие: поручением вопрос ещё не был.
        agenda_targets = (COL_NEW_QUESTIONS, COL_TRANSFER)
        disposition_events = [
            ev
            for ev in history
            if ev.timestamp is not None
            and start is not None
            and ev.timestamp < start
            and (
                # подготовительная правка назначения/описания в день
                # собрания (автор, название, запись) — факт обновления,
                # а не доказательство старого поручения
                ev.event_type in (
                    EventType.TASK_COMPLETED,
                    EventType.TASK_UNCOMPLETED,
                )
                or (
                    ev.event_type is EventType.TASK_MOVED
                    and ev.new_column_id
                    and ev.new_column_id not in agenda_targets
                )
            )
        ]
        # «В работе», «Ждут», «Свободные» до начала — признак старого поручения
        active_exec_before = col_before in (COL_IN_WORK, COL_WAITING, COL_FREE_TASKS)
        old_before = bool((bool(disposition_events) or active_exec_before) and not carried_before)

        # prior_disposition: False — доказанное отсутствие содержательных
        # событий до собрания; None — неполная история или неизвестное начало
        if start is None:
            prior_disposition: bool | None = None
        elif not history:
            # событий нет: при полной истории это доказанное отсутствие
            # содержательной предыстории (False — ТЗ §18.5 п.3: «полная
            # доступная история не показывает…»); при неполной истории
            # отсутствие не доказано (None)
            prior_disposition = (
                False
                if self.recon.task_events_coverage_complete_for(card.task_uuid)
                else None
            )
        elif disposition_events:
            prior_disposition = True
        else:
            prior_disposition = False

        # Колонка на начало собрания: приоритет у восстановленной по событиям;
        # если события состояния не доказали (пустая история) — прямой срез
        # повестки на момент сбора: факт «эта карточка была в «Новых вопросах»
        # верен и при неполном срезе (неполнота среза означает, что видны не
        # все карточки, а не то, что эта карточка там не была) — ТЗ Q2 §4.2.
        new_column_at_start = col_before == COL_NEW_QUESTIONS or (
            col_before is None and self._agenda_column(card.task_uuid) == COL_NEW_QUESTIONS
        )

        # явный конфликт доказательств: цепочка переходов не восстанавливается
        conflict = any(
            n.startswith("HISTORY_CHAIN_CONFLICT") for n in timeline.reconstruction_notes
        )

        ev = OriginEvidence(
            carried_before=carried_before,
            old_before=old_before,
            created_in_meeting=created_during,
            new_column_at_start=new_column_at_start,
            prior_disposition=prior_disposition,
            conflict=conflict,
        )
        supporting = prior_moves_transfer + moves
        return ev, supporting

    def _membership(
        self,
        cc: ClassifiedCard,
        *,
        created_during: bool,
        deleted_during: bool,
        substantive: list[BoardEvent],
        col_before: str | None,
    ) -> None:
        """Степень подтверждения принадлежности (ТЗ Q2 §4.4, исчерпывающе)."""
        timeline = cc.timeline

        # некарточное событие / другая доска / не существовала → excluded
        other_board = [
            ev
            for ev in timeline.all_events_during
            if _event_board_id(ev) is not None
            and _event_board_id(ev) != self.config.tasks_board_uuid
        ]
        if other_board:
            cc.membership = Membership.EXCLUDED
            cc.membership_reasons.append("TASK_OTHER_BOARD: event recorded on another board")
            cc.diagnostics.append("TASK_OTHER_BOARD")
            cc.add_evidence(other_board[0])
            return

        if created_during and deleted_during:
            strong = [
                ev
                for ev in substantive
                if ev.event_type
                in (EventType.TASK_MOVED, EventType.TASK_COMPLETED, EventType.TASK_UNCOMPLETED)
            ]
            if not strong:
                cc.membership = Membership.EXCLUDED
                cc.membership_reasons.append(
                    "TASK_DELETED: card created and deleted during meeting interval "
                    "without substantive action or decision"
                )
                cc.diagnostics.append("TASK_DELETED")
            else:
                cc.membership = Membership.UNCERTAIN
                cc.membership_reasons.append(
                    "TASK_DELETED_WITH_ACTION: created and deleted in window, "
                    "substantive action present; evidence uncertain"
                )
                cc.diagnostics.append("TASK_DELETED")
            return

        if deleted_during and not created_during:
            if substantive or (cc.card.description or "").strip():
                cc.membership = Membership.UNCERTAIN
                cc.membership_reasons.append(
                    "TASK_DELETED_IN_WINDOW: deleted during meeting; discussion not provable"
                )
                cc.diagnostics.append("TASK_DELETED")
            else:
                # окончательно удалённая без содержательной записи не
                # засоряет документ; ID сохраняется в реестре исключений
                cc.membership = Membership.EXCLUDED
                cc.membership_reasons.append(
                    "TASK_DELETED: deleted during meeting without substantive record"
                )
                cc.diagnostics.append("TASK_DELETED")
            return

        if substantive:
            cc.membership = Membership.CONFIRMED
            kinds = sorted({ev.event_type.value for ev in substantive})
            cc.membership_reasons.append(f"structured events during meeting interval: {kinds}")
            return

        if created_during:
            # создание зафиксировано; обсуждение не доказано (ТЗ Q2 §4.4)
            cc.membership = Membership.CONFIRMED
            cc.membership_reasons.append(
                "created during meeting window; creation recorded, discussion not proven"
            )
            return

        if col_before in CANDIDATE_COLUMNS_BEFORE:
            # была в повестке/активных колонках на начало без изменений:
            # повестка без подтверждения обсуждения (ТЗ §17.3, Q2 §4.4)
            cc.membership = Membership.AGENDA_ONLY
            cc.membership_reasons.append(
                "was in agenda columns before meeting; no events during meeting"
            )
            return

        # единственное свидетельство — в техническом хвосте / после конца
        if any(
            self.recon._after_end_before_collection(ev.timestamp)
            for ev in timeline.all_events_during
        ):
            cc.membership = Membership.UNCERTAIN
            cc.membership_reasons.append(
                "TASK_POST_MEETING_CHANGE: only evidence is after the meeting end"
            )
            return

        cc.membership = Membership.UNCERTAIN
        cc.membership_reasons.append("TASK_MEMBERSHIP_UNCERTAIN: no structured evidence")
        cc.diagnostics.append("TASK_MEMBERSHIP_UNCERTAIN")

    def _disposition(
        self,
        card: TaskCard,
        timeline: Timeline,
        *,
        created_during: bool,
    ) -> tuple[Disposition, str, BoardEvent | None]:
        """Состояние задачи по событиям окна (ТЗ Q2 §4.1); решение ≠ состояние."""
        start = self.recon.interval_start
        during = sorted(timeline.all_events_during, key=BoardEvent.sort_key)
        # Выполненность (execution) и колонка (column) — разные оси:
        # колонка «Обсуждено» не означает «Готово», а правка текста/комментарий
        # не доказывает обсуждение или результат.
        col_state: Disposition | None = None
        col_event: BoardEvent | None = None
        exec_done: bool | None = None
        exec_event: BoardEvent | None = None
        content_event: BoardEvent | None = None
        for ev in during:
            if ev.event_type is EventType.TASK_MOVED and ev.new_column_id in _MOVE_DISPOSITION:
                col_state = _MOVE_DISPOSITION[ev.new_column_id]
                col_event = ev
            elif ev.event_type is EventType.TASK_COMPLETED:
                # архивирование (TASK_ARCHIVED) сюда не относится
                exec_done = True
                exec_event = ev
            elif ev.event_type is EventType.TASK_UNCOMPLETED:
                exec_done = False
                exec_event = ev
            elif ev.event_type in (
                EventType.TASK_DESCRIPTION_CHANGED,
                EventType.TASK_COMMENT_ADDED,
            ):
                content_event = ev
        if col_state is Disposition.DISCUSSED:
            # колонка «Обсуждено» приоритетнее флага выполненности
            return Disposition.DISCUSSED, "moved to column state discussed in window", col_event
        if exec_done:
            return Disposition.COMPLETED, "task marked completed in window", exec_event
        if col_state is not None:
            return (
                col_state,
                f"moved to column state {col_state.value} in window",
                col_event,
            )
        if exec_done is False:
            return Disposition.IN_PROGRESS, "reopened in window", exec_event
        if content_event is not None:
            # факт обновления записи/комментария без результата
            return (
                Disposition.UNCHANGED,
                "content activity in window; outcome not changed",
                None,
            )
        if created_during:
            return Disposition.UNKNOWN, "created in window; outcome not recorded", None
        if start is not None and card.created_at is not None and card.created_at < start:
            return Disposition.UNCHANGED, "existed before meeting; no events in window", None
        return Disposition.UNKNOWN, "TASK_HISTORY_INCOMPLETE: state not provable", None

    def classify(
        self,
        card: TaskCard,
        timeline: Timeline,
        inclusion_reasons: list[str],
        histories: dict[str, list[BoardEvent]],
    ) -> ClassifiedCard:
        """Классификация одной карточки (ТЗ §18.5; Q2 §4.4–4.5)."""
        cc = ClassifiedCard(card=card, timeline=timeline, inclusion_reasons=list(inclusion_reasons))

        created_during = any(
            ev.event_type is EventType.TASK_CREATED and self.recon._during_meeting(ev.timestamp)
            for ev in timeline.all_events_during
        )
        # удаление/restore по порядку: поздний restore снимает deleted
        lifecycle = [
            ev
            for ev in list(timeline.all_events_during) + list(histories.get(card.task_uuid, []))
            if ev.timestamp is not None
            and ev.event_type in (EventType.TASK_DELETED, EventType.TASK_RESTORED)
            and (
                self.recon.inp.collection_boundary is None
                or ev.timestamp <= self.recon.inp.collection_boundary
            )
        ]
        lifecycle = sorted(
            lifecycle,
            key=lambda e: (e.timestamp, 1 if e.event_type is EventType.TASK_RESTORED else 0),
        )
        deleted_during = bool(
            lifecycle
            and lifecycle[-1].event_type is EventType.TASK_DELETED
            and any(self.recon._during_meeting(ev.timestamp) for ev in lifecycle)
        )
        moves = timeline.moves_during_meeting
        moved_to_transfer = any(m.new_column_id == COL_TRANSFER for m in moves)
        moved_to_newq = any(m.new_column_id == COL_NEW_QUESTIONS for m in moves)
        came_from_transfer = any(m.previous_column_id == COL_TRANSFER for m in moves)
        substantive = [
            ev for ev in timeline.all_events_during if ev.event_type in MEMBERSHIP_EVENT_TYPES
        ]

        # --- происхождение: доказательства → нормативный код (Q2 §4.5) ---
        oe, supporting = self._origin_evidence(
            card,
            timeline,
            histories,
            created_during=created_during,
            deleted_during=deleted_during,
            moves=moves,
        )
        cc.origin, cc.reason_code = classify_origin(oe)
        cc.classification_reasons.append(cc.reason_code or "ORIGIN_NOT_PROVEN")
        for ev in supporting:
            cc.add_evidence(ev)
        if cc.origin is QuestionOrigin.UNKNOWN:
            cc.diagnostics.append("TASK_CLASSIFICATION_UNCERTAIN")

        col_before = timeline.column_before_meeting

        # --- перенос / временный заход (ТЗ §18.2, §18.4) ---
        if moved_to_transfer:
            cc.transfer_registered = True
            cc.carried_note = True
            if cc.origin is QuestionOrigin.NEW:
                # перенос нового вопроса остаётся новым с отметкой (ТЗ §18.4);
                # new → carried в текущем собрании не меняет origin
                cc.classification_reasons.append("new question deferred: origin stays new")
            elif cc.origin is QuestionOrigin.UNKNOWN:
                cc.diagnostics.append("TASK_CLASSIFICATION_UNCERTAIN")
        elif came_from_transfer and moved_to_newq and cc.origin is QuestionOrigin.CARRIED:
            cc.classification_reasons.append("temporary visit to new questions ignored")

        # --- раздел (ТЗ §18.5 п.5) — независимо от происхождения ---
        if cc.membership.value == "excluded":
            cc.section = None
        elif cc.origin is QuestionOrigin.OLD:
            cc.section = Section.OLD_QUESTIONS
        elif cc.origin is QuestionOrigin.CARRIED:
            cc.section = Section.CARRIED_QUESTIONS
        elif cc.origin is QuestionOrigin.NEW:
            cc.section = Section.NEW_QUESTIONS
        else:
            cc.section = None  # неоднозначное — без раздела (ТЗ §18.6)

        # --- принадлежность (Q2 §4.4) ---
        self._membership(
            cc,
            created_during=created_during,
            deleted_during=deleted_during,
            substantive=substantive,
            col_before=col_before,
        )
        if cc.membership.value == "excluded":
            cc.section = None
        rename_events = [
            ev
            for ev in timeline.all_events_during
            if ev.event_type is EventType.TASK_RENAMED
        ]
        cc.change_registered = bool(substantive) or created_during or bool(rename_events)
        if rename_events and not substantive and not created_during:
            cc.diagnostics.append(
                "TASK_RENAMED_REGISTERED: title change recorded; discussion not proven"
            )
        cc.discussion_unknown = True  # факт обсуждения событиями не доказывается

        # --- состояние задачи (Q2 §4.1, независимая ось) ---
        cc.disposition, disp_reason, disp_ev = self._disposition(
            card, timeline, created_during=created_during
        )
        cc.classification_reasons.append(f"disposition: {disp_reason}")
        if disp_ev is not None:
            cc.add_evidence(disp_ev)

        # поздние изменения после окончания не попадают в собрание автоматически (ТЗ §15.5)
        post_end = [
            ev
            for ev in histories.get(card.task_uuid, [])
            if self.recon._after_end_before_collection(ev.timestamp)
        ]
        if post_end:
            cc.diagnostics.append("TASK_POST_MEETING_CHANGE")

        # противоречие колонка/выполненность сохраняется с диагностикой (ТЗ §8.5):
        # конфликт — только если «выполнена», но при этом в АКТИВНОЙ колонке
        ACTIVE_COLUMNS = {COL_IN_WORK, COL_WAITING, COL_FREE_TASKS, COL_NEW_QUESTIONS}
        col_end = timeline.column_at_end or card.column_id
        if card.completed is True and col_end in ACTIVE_COLUMNS:
            cc.diagnostics.append(
                "TASK_STATE_CONFLICT: completed flag=true with active column state="
                f"{col_end}"
            )
        if card.completed is True and col_end == COL_DISCUSSED:
            cc.diagnostics.append(
                "TASK_STATE_CONFLICT: completed flag=true with column state="
                f"{COL_DISCUSSED} (Обсуждено ≠ Готово)"
            )
            cc.classification_reasons.append(
                "completed flag and column 'Обсуждено' conflict; both recorded"
            )

        # недоступное содержимое — явный пропуск (Q2 §4.4)
        if not card.exists_now and card.description is None:
            cc.diagnostics.append("DECISION_SOURCE_UNAVAILABLE: card body not in snapshot")
        return cc
