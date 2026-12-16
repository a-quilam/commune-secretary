"""Реконструктор собрания (ТЗ §16, §17).

Строит множество кандидатов (объединение по UUID, ТЗ §17.1), восстанавливает
историческое положение карточек (ТЗ §16.4), определяет степени подтверждения
(ТЗ §17.2). Не использует текущее состояние как доказательство прошлого
состояния. Не изобретает хронологию обсуждения.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from commune_secretary.yougile.config import COL_DONE, COL_FREE_TASKS, COL_IN_WORK, COL_NEW_QUESTIONS, COL_TRANSFER, COL_WAITING, YouGileConfig
from commune_secretary.yougile.models import BoardEvent, EventType, Task

from .models import Membership, QuestionOrigin, TaskCard, Timeline

# Кандидатские колонки перед собранием (ТЗ §17.1 п.1; ТЗ §18.1)
CANDIDATE_COLUMNS_BEFORE = {
    COL_TRANSFER,
    COL_NEW_QUESTIONS,
    COL_FREE_TASKS,
    COL_WAITING,
    COL_IN_WORK,
}


@dataclass
class ReconstructionInput:
    """Вход реконструктора: снимок данных собрания."""

    meeting_date: str
    start: datetime | None
    end: datetime | None  # None если конец не записан
    collection_boundary: datetime | None  # техническая граница (среда 06:00)
    board_events: list[BoardEvent]
    tasks: dict[str, Task]
    task_histories: dict[str, list[BoardEvent]]
    agenda_mentions: dict[str, list[str]] = field(default_factory=dict)  # uuid -> ссылки из материалов


class Reconstruction:
    """Реконструкция состава собрания из истории событий."""

    def __init__(self, inp: ReconstructionInput, config: YouGileConfig | None = None):
        self.inp = inp
        self.config = config or YouGileConfig()
        self.diagnostics: list[str] = []
        # сортировка событий: стабильная (инвариант 6, ТЗ §31.12)
        self._events = sorted(inp.board_events, key=BoardEvent.sort_key)
        self._by_task: dict[str, list[BoardEvent]] = {}
        for ev in self._events:
            if ev.task_uuid:
                self._by_task.setdefault(ev.task_uuid, []).append(ev)
        # главный интервал: [start, end) при известном конце; иначе [start, collection)
        self.interval_start = inp.start
        if inp.end is not None:
            self.interval_end = inp.end
            self.interval_end_is_exact = True
        else:
            self.interval_end = inp.collection_boundary
            self.interval_end_is_exact = False

    # ==== Окна ====

    def _during_meeting(self, ts: datetime | None) -> bool:
        if ts is None:
            return False
        if self.interval_start is not None and ts < self.interval_start:
            return False
        if self.interval_end is not None and ts > self.interval_end:
            return False
        return True

    def _after_end_before_collection(self, ts: datetime | None) -> bool:
        """Поздние изменения: между окончанием и технической границей (ТЗ §15.5)."""
        if ts is None:
            return False
        if self.inp.end is None:
            return False
        if ts <= self.inp.end:
            return False
        if self.inp.collection_boundary is None or ts > self.inp.collection_boundary:
            return False
        return True

    # ==== История карточки ====

    def timeline_for(self, task_uuid: str) -> Timeline:
        """Восстановление положения карточки (ТЗ §16.4).

        Прямое воспроизведение от события создания либо обратное от
        завершённого перемещения; если невозможно — unknown и диагностика.
        """
        tl = Timeline(task_uuid=task_uuid)
        history_all = list(self.inp.task_histories.get(task_uuid, []))
        history_all.sort(key=BoardEvent.sort_key)
        during = [ev for ev in self._by_task.get(task_uuid, []) if self._during_meeting(ev.timestamp)]
        tl.all_events_during = during
        tl.moves_during_meeting = [ev for ev in during if ev.event_type is EventType.TASK_MOVED]

        # последовательность перемещений внутри собрания
        tl.column_at_end = self._column_at(during, self.inp.end, history_all)
        tl.column_at_collection = self._column_at(
            during + history_all, self.inp.collection_boundary, history_all
        )
        tl.column_now = (
            self.inp.tasks[task_uuid].column_id if task_uuid in self.inp.tasks else None
        )

        # колонка до начала собрания: из полной истории (до start)
        if self.inp.start is not None:
            tl.column_before_meeting = self._column_before(self.inp.start, task_uuid, history_all)
        else:
            tl.reconstruction_notes.append("MEETING_START_UNKNOWN: before-state not reconstructed")
            tl.reconstruction_possible = False

        if tl.column_before_meeting is None and history_all:
            # история есть, но исходная колонка не восстановлена
            tl.reconstruction_notes.append("MEETING_HISTORICAL_STATE_UNKNOWN: no column anchor before meeting")
        elif not history_all and not during:
            tl.reconstruction_notes.append("TASK_HISTORY_INCOMPLETE: no events available")
            tl.reconstruction_possible = False
        return tl

    def _apply_move(self, col: str | None, ev: BoardEvent) -> str | None:
        if ev.new_column_id:
            return ev.new_column_id
        return col

    def _column_at(
        self,
        events: list[BoardEvent],
        at: datetime | None,
        full_history: list[BoardEvent],
    ) -> str | None:
        """Колонка на момент `at` — последнее перемещение до момента."""
        if at is None:
            return None
        pool = [e for e in events if e.timestamp is not None and e.timestamp <= at and e.new_column_id]
        if pool:
            return pool[-1].new_column_id
        # обратное воспроизведение от последующего состояния (ТЗ §16.4)
        later = [
            e
            for e in full_history
            if e.timestamp is not None and e.timestamp > at and e.previous_column_id
        ]
        if later:
            later.sort(key=BoardEvent.sort_key)
            return later[0].previous_column_id
        return None

    def _column_before(self, start: datetime, task_uuid: str, full_history: list[BoardEvent]) -> str | None:
        """Колонка непосредственно перед началом собрания."""
        prior = [
            e
            for e in full_history
            if e.timestamp is not None and e.timestamp < start and e.new_column_id
        ]
        if prior:
            prior.sort(key=BoardEvent.sort_key)
            return prior[-1].new_column_id
        # без предшествующих перемещений: создание до собрания без истории колонок
        created = [
            e
            for e in full_history
            if e.event_type is EventType.TASK_CREATED and e.timestamp is not None
        ]
        if created:
            # создание до собрания: колонка создания неизвестна из событий;
            # обратное воспроизведение от первого последующего перемещения
            later = [
                e
                for e in full_history
                if e.timestamp is not None
                and e.timestamp >= start
                and e.previous_column_id
            ]
            if later:
                later.sort(key=BoardEvent.sort_key)
                return later[0].previous_column_id
        return None

    # ==== Множество кандидатов (ТЗ §17.1) ====

    def candidate_uuids(self) -> dict[str, list[str]]:
        """Объединение кандидатов по UUID; возвращает uuid -> основания включения."""
        reasons: dict[str, list[str]] = {}

        def add(uid: str, reason: str) -> None:
            if not uid:
                return
            reasons.setdefault(uid, [])
            if reason not in reasons[uid]:
                reasons[uid].append(reason)

        # 1) карточки в релевантных колонках перед собранием (из историй)
        for uid, history in self.inp.task_histories.items():
            col = self._column_before(self.inp.start, uid, history) if self.inp.start else None
            if col in CANDIDATE_COLUMNS_BEFORE:
                add(uid, "was_in_candidate_column_before_meeting")

        # 2) действующие задачи предыдущих собраний — покрыты п.1 через истории
        #    (истории запрошены с предыдущего собрания; отдельного реестра нет)

        # 3) созданные во время собрания
        for ev in self._events:
            if ev.event_type is EventType.TASK_CREATED and self._during_meeting(ev.timestamp):
                add(ev.task_uuid or "", "created_during_meeting")

        # 4) перемещённые во время собрания
        for ev in self._events:
            if ev.event_type is EventType.TASK_MOVED and self._during_meeting(ev.timestamp):
                add(ev.task_uuid or "", "moved_during_meeting")

        # 5) любые относящиеся к собранию изменения
        for ev in self._events:
            if self._during_meeting(ev.timestamp):
                add(ev.task_uuid or "", "changed_during_meeting")

        # 6) записи решений — добавляются классификатором решений отдельно
        #    (агенда/описания проверяются на этапе классификации)

        # 7) восстановленные/архивированные/удалённые в интервале
        for ev in self._events:
            if ev.event_type in (EventType.TASK_ARCHIVED, EventType.TASK_RESTORED, EventType.TASK_DELETED):
                if self._during_meeting(ev.timestamp):
                    add(ev.task_uuid or "", "archival_change_during_meeting")
                elif self._after_end_before_collection(ev.timestamp):
                    add(ev.task_uuid or "", "archival_change_after_end")

        # 8) явно упомянутые в материалах собрания
        for uid in self.inp.agenda_mentions:
            add(uid, "mentioned_in_meeting_materials")

        return {k: v for k, v in reasons.items() if k}

    # ==== Карточки ====

    def card_for(self, task_uuid: str) -> TaskCard | None:
        t = self.inp.tasks.get(task_uuid)
        if t is None:
            return None
        card = TaskCard(
            task_uuid=task_uuid,
            public_id=t.public_id,
            title=t.title,
            description=t.description,
            exists_now=not t.deleted,
            created_at=t.created_at,
            completed=t.completed,
            archived=t.archived,
            column_id=t.column_id,
            stickers=dict(t.stickers),
            url=t.url,
        )
        return card
