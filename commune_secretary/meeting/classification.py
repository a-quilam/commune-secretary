"""Детерминированный классификатор вопросов (ТЗ §18).

Четыре независимых измерения: происхождение, состояние, тема, решение.
Тематическая классификация естественного языка запрещена; тематические
стикеры не обязательны. Классификация — по доказанному происхождению,
предшествующей истории и событиям собрания, никогда по одному конечному
columnId (ТЗ §18.5).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from commune_secretary.yougile.config import (
    COL_FREE_TASKS,
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
    COL_WAITING,
)
from commune_secretary.yougile.models import BoardEvent, EventType

from .models import Membership, QuestionOrigin, Section, TaskCard, Timeline
from .reconstruction import CANDIDATE_COLUMNS_BEFORE, Reconstruction


@dataclass
class ClassifiedCard:
    """Результат классификации одной карточки."""

    card: TaskCard
    timeline: Timeline
    origin: QuestionOrigin = QuestionOrigin.UNKNOWN
    membership: Membership = Membership.UNCERTAIN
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


class Classifier:
    """Классификация кандидатов по правилам ТЗ §18."""

    def __init__(self, recon: Reconstruction):
        self.recon = recon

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

    def _prior_meeting_evidence(
        self, task_uuid: str, histories: dict[str, list[BoardEvent]], start: datetime | None
    ) -> bool:
        """Есть ли свидетельства принадлежности предыдущим собраниям (ТЗ §18.5 п.2).

        Свидетельство: перемещение в повесточные колонки до начала текущего
        собрания, либо создание задолго до него с активной историей.
        """
        if start is None:
            return False
        for e in histories.get(task_uuid, []):
            if e.timestamp is None or e.timestamp >= start:
                continue
            if e.event_type is EventType.TASK_MOVED and e.new_column_id in (
                COL_NEW_QUESTIONS,
                COL_TRANSFER,
            ):
                return True
        return False

    def classify(
        self,
        card: TaskCard,
        timeline: Timeline,
        inclusion_reasons: list[str],
        histories: dict[str, list[BoardEvent]],
    ) -> ClassifiedCard:
        """Классификация одной карточки (ТЗ §18.5 порядок применения правил)."""
        cc = ClassifiedCard(card=card, timeline=timeline, inclusion_reasons=list(inclusion_reasons))
        start = self.recon.interval_start
        end = self.recon.interval_end

        # --- доказанное происхождение (ТЗ §18.5 п.1) ---
        created_during = any(
            ev.event_type is EventType.TASK_CREATED and self.recon._during_meeting(ev.timestamp)
            for ev in timeline.all_events_during
        )
        prior_evidence = self._prior_meeting_evidence(card.task_uuid, histories, start)

        # состояние непосредственно перед собранием (ТЗ §18.5 п.3)
        col_before = timeline.column_before_meeting
        in_transfer_before = col_before == COL_TRANSFER
        in_newq_before = col_before == COL_NEW_QUESTIONS

        # события текущего собрания (ТЗ §18.5 п.4)
        moves = timeline.moves_during_meeting
        moved_to_transfer = any(m.new_column_id == COL_TRANSFER for m in moves)
        moved_to_newq = any(m.new_column_id == COL_NEW_QUESTIONS for m in moves)
        came_from_transfer = any(m.previous_column_id == COL_TRANSFER for m in moves)

        # --- происхождение ---
        if prior_evidence:
            # принадлежность предыдущим собраниям подтверждена
            if in_transfer_before or came_from_transfer or moved_to_transfer:
                cc.origin = QuestionOrigin.CARRIED
                cc.classification_reasons.append("prior meeting evidence + transfer state")
                if came_from_transfer and moved_to_newq and moved_to_transfer:
                    cc.classification_reasons.append("temporary visit to new questions ignored")
                    cc.carried_note = True
                elif moved_to_transfer:
                    cc.carried_note = True
            elif in_newq_before or moved_to_newq:
                # была в «Новых вопросах» до собрания, но связана с прошлыми —
                # правила ТЗ §18.3: допускается new, если нет свидетельств
                # предыдущих собраний; они есть -> перенос/старое
                cc.origin = QuestionOrigin.CARRIED if in_transfer_before else QuestionOrigin.OLD
                cc.classification_reasons.append(
                    "prior meeting evidence; new-questions state alone does not make it new"
                )
            else:
                cc.origin = QuestionOrigin.OLD
                cc.classification_reasons.append(
                    "prior meeting evidence; active card before meeting"
                )
        elif created_during:
            cc.origin = QuestionOrigin.NEW
            cc.classification_reasons.append("created during meeting")
        elif in_transfer_before:
            # ТЗ §18.2: находилась в «Переносе» до собрания — перенесённый вопрос.
            # Временный заход в «Новые вопросы» (§18.2, §23.1) не делает её новой.
            cc.origin = QuestionOrigin.CARRIED
            cc.classification_reasons.append("in transfer column before meeting (reconstructed)")
            if came_from_transfer and moved_to_newq:
                cc.classification_reasons.append("temporary visit to new questions ignored")
            cc.carried_note = True
        elif col_before == COL_NEW_QUESTIONS:
            # создана заранее и находилась в «Новых вопросах» без свидетельств
            # прошлых собраний (ТЗ §18.3)
            cc.origin = QuestionOrigin.NEW
            cc.classification_reasons.append(
                "in new questions before meeting; no prior-meeting evidence"
            )
            if moved_to_transfer:
                cc.carried_note = True  # перенос нового вопроса (ТЗ §18.4)
        elif col_before in CANDIDATE_COLUMNS_BEFORE - {COL_NEW_QUESTIONS, COL_TRANSFER}:
            cc.origin = QuestionOrigin.OLD
            cc.classification_reasons.append("active execution column before meeting")
        elif moved_to_newq:
            # колонка до собрания неизвестна; заход в «Новые вопросы» —
            # только предварительная классификация (ТЗ §18.3, §18.6)
            cc.origin = QuestionOrigin.NEW
            cc.classification_reasons.append(
                "TASK_CLASSIFICATION_UNCERTAIN: new-questions visit without recoverable before-state (preliminary)"
            )
            cc.diagnostics.append("TASK_CLASSIFICATION_UNCERTAIN")
        else:
            cc.origin = QuestionOrigin.UNKNOWN
            cc.classification_reasons.append("TASK_CLASSIFICATION_UNCERTAIN: insufficient history")
            cc.diagnostics.append("TASK_CLASSIFICATION_UNCERTAIN")

        # повторный перенос: перемещение в «Перенос» в этом собрании
        if moved_to_transfer:
            cc.transfer_registered = True
            if cc.origin is QuestionOrigin.NEW:
                # перенос нового вопроса остаётся в новых с отметкой (ТЗ §18.4)
                cc.section = Section.NEW_QUESTIONS
            elif cc.origin is QuestionOrigin.UNKNOWN:
                cc.diagnostics.append("TASK_CLASSIFICATION_UNCERTAIN")

        # --- состояние вопроса (ТЗ §18.5 п.5) — независимо от происхождения ---
        if cc.section is None:
            if cc.origin is QuestionOrigin.OLD:
                cc.section = Section.OLD_QUESTIONS
            elif cc.origin is QuestionOrigin.CARRIED:
                cc.section = Section.CARRIED_QUESTIONS
            elif cc.origin is QuestionOrigin.NEW:
                cc.section = Section.NEW_QUESTIONS
            else:
                cc.section = None  # неоднозначное — без раздела (ТЗ §18.6)

        # --- степень подтверждения (ТЗ §17.2) ---
        structured_evidence = (
            bool(timeline.moves_during_meeting)
            or created_during
            or any(ev.event_type is not EventType.TASK_CREATED for ev in timeline.all_events_during)
        )
        if (
            card.created_at
            and start
            and card.created_at > start
            and card.created_at <= (end or start)
        ):
            created_in_window = True
        else:
            created_in_window = False
        if structured_evidence:
            cc.membership = Membership.CONFIRMED
            cc.membership_reasons.append("structured events during meeting interval")
        elif in_transfer_before or in_newq_before or col_before in CANDIDATE_COLUMNS_BEFORE:
            # в повестке без изменений: повестка без подтверждения обсуждения (ТЗ §17.3)
            cc.membership = Membership.AGENDA_ONLY
            cc.membership_reasons.append(
                "was in agenda columns before meeting; no events during meeting"
            )
        elif created_in_window:
            cc.membership = Membership.CONFIRMED
            cc.membership_reasons.append("created during meeting window")
        else:
            cc.membership = Membership.UNCERTAIN
            cc.membership_reasons.append("TASK_MEMBERSHIP_UNCERTAIN: no structured evidence")
            cc.diagnostics.append("TASK_MEMBERSHIP_UNCERTAIN")

        # факт переноса / изменения фиксируем отдельно от обсуждения (ТЗ §17.3)
        cc.change_registered = structured_evidence
        cc.discussion_unknown = True  # факт обсуждения событиями не доказывается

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
        # (Готово/Обсуждено/Перенос совместимы с completed; активные — нет).
        ACTIVE_COLUMNS = {COL_IN_WORK, COL_WAITING, COL_FREE_TASKS, COL_NEW_QUESTIONS}
        if card.completed is True and timeline.column_at_end in ACTIVE_COLUMNS:
            cc.diagnostics.append("TASK_STATE_CONFLICT: completed flag with active column state")

        return cc
