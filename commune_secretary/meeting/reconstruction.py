"""Реконструктор собрания (ТЗ §16, §17).

Строит множество кандидатов (объединение по UUID, ТЗ §17.1), восстанавливает
историческое положение карточек (ТЗ §16.4), определяет степени подтверждения
(ТЗ §17.2). Не использует текущее состояние как доказательство прошлого
состояния. Не изобретает хронологию обсуждения.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from commune_secretary.yougile.config import (
    COL_FREE_TASKS,
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
    COL_WAITING,
    YouGileConfig,
)
from commune_secretary.yougile.models import BoardEvent, CardCoverage, EventType, Task
from commune_secretary.yougile.source import event_dedupe_key

from .decisions import DATE_LINE_RE, EXPLICIT_DECISION_RE, _has_decision_marker, _resolve_year
from .models import TaskCard, Timeline
from .readable import html_to_readable
from .timeline import rewind_field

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
    agenda_mentions: dict[str, list[str]] = field(
        default_factory=dict
    )  # uuid -> ссылки из материалов
    # Q2 §4.2: снимок повестки/активных колонок на момент сбора (agenda_at_start)
    # с флагом полноты; частично полученный источник не считается полным
    agenda_at_start: dict[str, dict] = field(default_factory=dict)
    agenda_at_start_complete: bool | None = None
    captured_at: datetime | None = None  # момент получения снимка
    coverage_complete: bool = True  # страницы/истории получены полностью
    # Per-card покрытие из контракта YouGile: неполнота конкретной карточки
    # не делает неполными остальные и не заменяется глобальным флагом.
    card_coverage: dict[str, CardCoverage] = field(default_factory=dict)


class Reconstruction:
    """Реконструкция состава собрания из истории событий."""

    def __init__(self, inp: ReconstructionInput, config: YouGileConfig | None = None):
        self.inp = inp
        self.config = config or YouGileConfig()
        self.diagnostics: list[str] = []
        # сортировка событий: стабильная (инвариант 6, ТЗ §31.12);
        # дубликаты событий отбрасываются по стабильному ключу (ТЗ Q2 §4.3)
        self._events = []
        seen: set[str] = set()
        for ev in sorted(inp.board_events, key=BoardEvent.sort_key):
            key = event_dedupe_key(ev)
            if key in seen:
                continue
            seen.add(key)
            self._events.append(ev)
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
        return not (self.interval_end is not None and ts > self.interval_end)

    def _after_end_before_collection(self, ts: datetime | None) -> bool:
        """Поздние изменения: между окончанием и технической границей (ТЗ §15.5)."""
        if ts is None or self.inp.end is None or ts <= self.inp.end:
            return False
        return not (self.inp.collection_boundary is None or ts > self.inp.collection_boundary)

    # ==== Per-card coverage (контракт CardCoverage) ====

    def coverage_for(self, task_uuid: str) -> CardCoverage | None:
        return self.inp.card_coverage.get(task_uuid)

    def coverage_errors(self, task_uuid: str) -> list[str]:
        cov = self.coverage_for(task_uuid)
        return list(cov.errors) if cov is not None else []

    def coverage_complete_for(self, task_uuid: str) -> bool:
        """Полнота истории конкретной карточки.

        Если per-card карта передана — используется только она (глобальный
        coverage_complete для этой карточки не применяется). Карточка без
        записи в карте при наличии per-card данных считается непокрытой:
        пустой ответ не выдаётся за успешную полную выборку.
        """
        if self.inp.card_coverage:
            cov = self.coverage_for(task_uuid)
            if cov is None:
                # карточка не попала в per-card карту: не обвиняем её из-за
                # ошибки другой карточки, используем общий флаг сбора
                return self.inp.coverage_complete
            if not cov.card_fetched or not cov.history_fetched or not cov.interval_covered:
                return False
            return not cov.errors
        return self.inp.coverage_complete

    # Коды ошибок чтения ЧАТА (chat-сообщения) — не источники событий
    # перемещений. История перемещений приходит отдельным запросом
    # (task-events) и может быть получена полностью даже при недоступном чате.
    CHAT_SOURCE_ERROR_CODES = frozenset(
        {
            "chat_unavailable",
            "chat_pagination_incomplete",
            "chat_total_invalid",
            "chat_total_mismatch",
            "chat_messages_invalid",
            "chat_messages_missing",
            "chat_cursor_repeated",
            "chat_page_repeated",
            "message_duplicate_conflict",
        }
    )

    def task_events_coverage_complete_for(self, task_uuid: str) -> bool:
        """Полнота истории перемещений (task-events) карточки.

        В отличие от coverage_complete_for, ошибки чтения чата не обнуляют
        покрытие: они относятся к chat-сообщениям, а не к событиям карточки.
        Ошибки карточки/истории/интервала по-прежнему делают покрытие неполным.
        """
        if self.inp.card_coverage:
            cov = self.coverage_for(task_uuid)
            if cov is None:
                return self.inp.coverage_complete
            if not cov.card_fetched or not cov.history_fetched or not cov.interval_covered:
                return False
            return not any(
                err not in self.CHAT_SOURCE_ERROR_CODES for err in cov.errors
            )
        return self.inp.coverage_complete

    def card_source_unavailable(self, task_uuid: str, *reasons: str) -> bool:
        cov = self.coverage_for(task_uuid)
        if cov is None:
            return False
        if not cov.card_fetched:
            return True
        return any(err in cov.errors for err in reasons)

    # ==== История карточки ====

    def timeline_for(self, task_uuid: str) -> Timeline:
        """Восстановление положения карточки (ТЗ §16.4).

        Прямое воспроизведение от события создания либо обратное от
        завершённого перемещения; если невозможно — unknown и диагностика.
        """
        tl = Timeline(task_uuid=task_uuid)
        history_all = list(self.inp.task_histories.get(task_uuid, []))
        history_all.sort(key=BoardEvent.sort_key)
        during = [
            ev for ev in self._by_task.get(task_uuid, []) if self._during_meeting(ev.timestamp)
        ]
        tl.all_events_during = during
        tl.moves_during_meeting = [ev for ev in during if ev.event_type is EventType.TASK_MOVED]

        # последовательность перемещений внутри собрания; опирается на ту же
        # объединённую историю, что и column_at_collection: перемещение,
        # известное только из истории карточки, не теряется (лента доски может
        # быть неполной)
        tl.column_at_end = self._column_at(during + history_all, self.inp.end, history_all)
        tl.column_at_collection = self._column_at(
            during + history_all, self.inp.collection_boundary, history_all
        )
        tl.column_now = self.inp.tasks[task_uuid].column_id if task_uuid in self.inp.tasks else None

        # колонка до начала собрания: исторический срез rewind_field (ТЗ Q2 §4.3).
        # Актуальный card.column_id как прошлым состоянием не используется:
        # rewind идёт по цепочке переходов с доказательностью.
        if self.inp.start is not None:
            current_col = tl.column_now
            captured_at = self.inp.captured_at or self.inp.collection_boundary
            hv = rewind_field(
                current_col,
                history_all,
                self.inp.start,
                captured_at=captured_at,
                coverage_complete=self.task_events_coverage_complete_for(task_uuid),
                value_of=lambda e: e.new_column_id,
            )
            if hv.proven:
                tl.column_before_meeting = hv.value
                if hv.reason == "OBJECT_NOT_EXISTING_AT_CUT":
                    tl.reconstruction_notes.append(
                        "OBJECT_NOT_EXISTING_AT_CUT: card did not exist before meeting start"
                    )
                    tl.existed_at_start = False
                else:
                    tl.existed_at_start = True
            else:
                tl.reconstruction_notes.append(f"{hv.reason}: before-state not reconstructed")
                if hv.reason == "HISTORY_CHAIN_CONFLICT":
                    tl.reconstruction_possible = False
        else:
            tl.reconstruction_notes.append("MEETING_START_UNKNOWN: before-state not reconstructed")
            tl.reconstruction_possible = False

        if tl.column_before_meeting is None and history_all:
            # история есть, но исходная колонка не восстановлена
            tl.reconstruction_notes.append(
                "MEETING_HISTORICAL_STATE_UNKNOWN: no column anchor before meeting"
            )
        elif not history_all and not during:
            # неполнота истории — только когда источник неполный; при полном
            # покрытии пустая история есть доказанное отсутствие событий
            # (ТЗ §18.5 п.3), а не дефект источника
            if not self.task_events_coverage_complete_for(task_uuid):
                tl.reconstruction_notes.append("TASK_HISTORY_INCOMPLETE: no events available")
            else:
                tl.reconstruction_notes.append("TASK_HISTORY_EMPTY: no events in available history")
            tl.reconstruction_possible = False
        for err in self.coverage_errors(task_uuid):
            tl.reconstruction_notes.append(f"CARD_COVERAGE: {err}")
        return tl

    def _apply_move(self, col: str | None, ev: BoardEvent) -> str | None:
        if ev.new_column_id:
            return ev.new_column_id
        return col

    @staticmethod
    def resolve_same_ts(events: list[BoardEvent]) -> list[BoardEvent]:
        """Детерминированный порядок перемещений с одинаковым временем.

        При равных timestamp порядок не должен зависеть от входа (инвариант 6,
        ТЗ §31.12) и должен следовать цепочке переходов: событие X→Y идёт после
        того, которое привело карточку в X. Ничья внутри одного «уровня»
        разрешается сортировкой по содержанию (sort_key полностью упорядочивает).
        """
        if len(events) < 2:
            return list(events)
        # один и тот же переход может прийти из двух источников (лента доски и
        # история карточки) с разными event_id: это одно перемещение, а не
        # возврат в прежнюю колонку — дубликат перехода не переупорядочивается
        seen: set[tuple] = set()
        deduped: list[BoardEvent] = []
        for e in sorted(events, key=BoardEvent.sort_key):
            key = (
                e.timestamp.timestamp() if e.timestamp is not None else None,
                e.previous_column_id,
                e.new_column_id,
            )
            if key in seen:
                continue
            seen.add(key)
            deduped.append(e)
        remaining = deduped
        ordered: list[BoardEvent] = []
        current: str | None = None
        while remaining:
            # продолжение цепочки: событие, стартующее из текущей колонки
            nxt = next(
                (e for e in remaining if current is not None and e.previous_column_id == current),
                None,
            )
            if nxt is None:
                # цепочка ещё не начата либо разорвана: берём минимальный по sort_key
                nxt = remaining[0]
            ordered.append(nxt)
            remaining.remove(nxt)
            current = nxt.new_column_id or current
        return ordered

    def _column_at(
        self,
        events: list[BoardEvent],
        at: datetime | None,
        full_history: list[BoardEvent],
    ) -> str | None:
        """Колонка на момент `at` — последнее перемещение до момента.

        При равных временах порядок детерминирован по цепочке переходов
        (resolve_same_ts), а не по входу: перестановка событий с той же
        хронологией не меняет результат (инвариант 6, ТЗ §31.12).
        """
        if at is None:
            return None
        pool = [
            e for e in events if e.timestamp is not None and e.timestamp <= at and e.new_column_id
        ]
        if pool:
            return self.resolve_same_ts(pool)[-1].new_column_id
        # обратное воспроизведение от последующего состояния (ТЗ §16.4)
        later = [
            e
            for e in full_history
            if e.timestamp is not None and e.timestamp > at and e.previous_column_id
        ]
        if later:
            return self.resolve_same_ts(later)[0].previous_column_id
        return None

    def _column_before(
        self, start: datetime, task_uuid: str, full_history: list[BoardEvent]
    ) -> str | None:
        """Колонка непосредственно перед началом собрания.

        Прямое воспроизведение от последнего предшествующего перемещения;
        если предшествующих перемещений нет — обратное воспроизведение от
        первого известного последующего перемещения (ТЗ §16.4).
        """
        col, _reason = self._column_before_state(start, task_uuid, full_history)
        return col

    def _column_before_state(
        self, start: datetime | None, task_uuid: str, full_history: list[BoardEvent]
    ) -> tuple[str | None, str | None]:
        if start is None:
            return None, None
        # rewind по настоящим move-переходам; если предшествующих move нет,
        # при достаточном покрытии истории текущая колонка и есть состояние
        # на начало (rewind_field вернёт её как доказанную).
        current_col = (
            self.inp.tasks[task_uuid].column_id if task_uuid in self.inp.tasks else None
        )
        hv = rewind_field(
            current_col,
            full_history,
            start,
            captured_at=self.inp.captured_at or self.inp.collection_boundary,
            coverage_complete=self.task_events_coverage_complete_for(task_uuid),
            value_of=lambda e: e.new_column_id,
        )
        if hv.proven and hv.reason != "OBJECT_NOT_EXISTING_AT_CUT":
            return (hv.value if isinstance(hv.value, str) else None), hv.reason
        return None, hv.reason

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
            col, col_reason = (
                self._column_before_state(self.inp.start, uid, history)
                if self.inp.start
                else (None, None)
            )
            if col in CANDIDATE_COLUMNS_BEFORE:
                add(uid, "was_in_candidate_column_before_meeting")
            elif col_reason in ("HISTORY_CHAIN_CONFLICT", "HISTORY_COVERAGE_UNKNOWN"):
                # неопределённость не выкидывает карточку: она попадёт в блок
                # «Не удалось отнести к разделу», а не исчезнет из документа
                add(uid, "history_state_uncertain_before_meeting")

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
            if ev.event_type in (
                EventType.TASK_ARCHIVED,
                EventType.TASK_RESTORED,
                EventType.TASK_DELETED,
            ):
                if self._during_meeting(ev.timestamp):
                    add(ev.task_uuid or "", "archival_change_during_meeting")
                elif self._after_end_before_collection(ev.timestamp):
                    add(ev.task_uuid or "", "archival_change_after_end")

        # 8) явно упомянутые в материалах собрания
        for uid in self.inp.agenda_mentions:
            add(uid, "mentioned_in_meeting_materials")

        # 9b) карточки с per-card ошибками покрытия всё равно попадают в
        # диагностику/карточки, но не блокируют остальные (контракт Coverage)
        for uid, cov in self.inp.card_coverage.items():
            if cov.errors or not cov.card_fetched or not cov.history_fetched:
                add(uid, "card_coverage_issue")

        # 9) карточки в повестке/активных колонках на момент сбора (Q2 §4.2):
        # «Новые вопросы», «Перенос», открытые старые поручения — кандидаты
        # на проверку, не автоматически обсуждённые
        for uid, info in self.inp.agenda_at_start.items():
            if isinstance(info, dict) and info.get("foreign_board") is True:
                continue  # соседние проекты не включаются
            add(uid, "in_agenda_or_active_column_at_collection")
        if self.inp.agenda_at_start_complete is False and self.inp.agenda_at_start:
            # частично недоступный источник: полученное сохранено, но полный
            # список повестки не выдаётся за полный
            self.diagnostics.append("AGENDA_AT_START_INCOMPLETE")

        # 10) технический хвост (end, cutoff] — только при независимой связи
        # с вопросом, уже подтверждённым в окне (ТЗ Q2 §4.2)
        if (
            self.inp.end is not None
            and self.inp.collection_boundary is not None
            and self.inp.end < self.inp.collection_boundary
        ):
            window_uuids = set(reasons)
            for ev in self._events:
                ts = ev.timestamp
                if (
                    ts is not None
                    and ev.task_uuid
                    and self.inp.end < ts <= self.inp.collection_boundary
                    and ev.task_uuid in window_uuids
                ):
                    add(ev.task_uuid, "linked_event_in_technical_tail")

        # 11) явно датированная запись решения/обсуждения этого собрания (Q2 §4.2)
        for uid, t in self.inp.tasks.items():
            desc = t.description or ""
            if not desc.strip():
                continue
            if EXPLICIT_DECISION_RE.search(desc) or _has_decision_marker(desc):
                add(uid, "explicit_decision_record_in_description")
                continue
            if self._desc_dates_this_meeting(desc):
                add(uid, "dated_decision_record_of_this_meeting")

        return {k: v for k, v in reasons.items() if k}

    def _desc_dates_this_meeting(self, desc: str) -> bool:
        """Есть ли в тексте датированная запись именно этого собрания."""
        if not self.inp.meeting_date:
            return False
        y, m, d = (int(x) for x in self.inp.meeting_date.split("-"))
        meeting_day = date(y, m, d)
        text = html_to_readable(desc) if "<" in desc else desc
        end_day = self.inp.end.date() if self.inp.end is not None else None
        for line in text.splitlines():
            m2 = DATE_LINE_RE.match(line.strip())
            if not m2:
                continue
            day, month = int(m2.group(1)), int(m2.group(2))
            year_raw = int(m2.group(3)) if m2.group(3) else None
            if not (1 <= day <= 31 and 1 <= month <= 12):
                continue
            resolved = _resolve_year(day, month, year_raw, meeting_day)
            if resolved is None:
                continue
            try:
                rec_day = date(resolved, month, day)
            except ValueError:
                continue
            if rec_day == meeting_day:
                return True
            # запись после полуночи до окончания собрания может относиться
            # к собранию предыдущего дня
            if (
                end_day is not None
                and end_day > meeting_day
                and rec_day == end_day
            ):
                return True
        return False

    # ==== Карточки ====

    def card_for(self, task_uuid: str) -> TaskCard | None:
        t = self.inp.tasks.get(task_uuid)
        if t is None:
            # недоступная карточка (удалена/не получена): unknown-кандидат
            # с причиной вместо выбрасывания (ТЗ Q2 §4.2)
            return TaskCard(task_uuid=task_uuid, exists_now=False, title=None)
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
