"""Collector: сбор нормализованных данных источника для снимка (ТЗ §11).

Преобразует ответы источника (любого адаптера) в структуры снимка:
дословные страницы, события, карточки, истории. Не интерпретирует
продуктово — только нормализует и фиксирует полноту/ошибки.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from commune_secretary.clock import SystemClock

from .config import SourceDiagnostics, YouGileConfig
from .errors import SourceError
from .models import BoardEvent, DataSourceKind, MeetingPage, Task
from .timeparse import TIME_ALGORITHM_VERSION


def event_to_snapshot(e: BoardEvent) -> dict:
    return {
        "event_id": e.event_id,
        "timestamp": e.timestamp.isoformat() if e.timestamp else None,
        "task_uuid": e.task_uuid,
        "task_public_id": e.task_public_id,
        "event_type": e.event_type.value,
        "previous_column_id": e.previous_column_id,
        "new_column_id": e.new_column_id,
        "previous_value": e.previous_value,
        "new_value": e.new_value,
        "source": e.source,
        "diagnostic_code": e.diagnostic_code,
        "raw_event": e.raw_event,
    }


def task_to_snapshot(t: Task) -> dict:
    return {
        "public_id": t.public_id,
        "title": t.title,
        "description": t.description,
        "column_id": t.column_id,
        "completed": t.completed,
        "archived": t.archived,
        "deleted": t.deleted,
        "assignee_user_ids": list(t.assignee_user_ids),
        "stickers": dict(t.stickers),
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
        "url": t.url,
        "raw": t.raw,
    }


def page_to_snapshot(p: MeetingPage) -> dict:
    return {
        "page_uuid": p.page_uuid,
        "title": p.title,
        "content_markdown": p.content_markdown,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        "raw": p.raw,
    }


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


@dataclass
class CollectedData:
    """Нормализованные данные одного сбора."""

    meeting_page: MeetingPage | None = None
    board_events: list[BoardEvent] = field(default_factory=list)
    tasks: dict[str, Task] = field(default_factory=dict)
    task_histories: dict[str, list[BoardEvent]] = field(default_factory=dict)
    sticker_definitions: list[dict] = field(default_factory=list)
    completeness: dict = field(default_factory=dict)
    diagnostics: SourceDiagnostics = field(default_factory=SourceDiagnostics)
    # происхождение времени снимка (ТЗ Q1 §C)
    time_metadata: dict = field(default_factory=dict)
    source_kind: str = DataSourceKind.REAL_YOUGILE.value
    # Q2 §4.2: повестка/активные колонки на момент сбора + флаг полноты.
    # Отсутствующий флаг не считается полным списком (пустое ≠ полное).
    agenda_at_start: dict = field(default_factory=dict)
    agenda_at_start_complete: bool | None = None

    def mark_incomplete(self, code: str, message: str, **kw) -> None:
        self.completeness[code] = {"message": message, **kw}
        self.diagnostics.add(code, message, **kw)


class MeetingCollector:
    """Собирает данные конкретного собрания из источника.

    Источник получает через колбэки (source-агностично): страницы шапки,
    события доски, карточки, истории. Ошибка одного объекта не роняет сбор.
    """

    def __init__(
        self,
        source,
        config: YouGileConfig | None = None,
        source_kind: str | None = None,
        now_provider: Callable[[], datetime] | None = None,
    ):
        self.source = source
        self.config = config or YouGileConfig()
        self.source_kind = source_kind or getattr(
            source, "source_kind", DataSourceKind.REAL_YOUGILE.value
        )
        # время только через инжектируемый провайдер (правило clock.py)
        self._now = now_provider or (lambda: SystemClock().now())

    def time_metadata(self) -> dict:
        """Метаданные происхождения времени снимка (ТЗ Q1 §C)."""
        return {
            "source_naive_timezone": self.config.source_naive_timezone,
            "timezone_provenance": self.config.source_naive_timezone_provenance,
            "timezone_verified_range": None,
            "captured_at": self._now().isoformat(),
            "time_algorithm_version": TIME_ALGORITHM_VERSION,
        }

    def collect(
        self,
        *,
        meeting_page_uuid: str,
        since: datetime | None = None,
        until: datetime | None = None,
        task_uuids: list[str] | None = None,
        include_histories: bool = True,
    ) -> CollectedData:
        out = CollectedData(source_kind=self.source_kind)
        out.time_metadata = self.time_metadata()

        # 1) страница шапки
        try:
            out.meeting_page = self.source.get_meeting_page(meeting_page_uuid)
        except SourceError as e:
            out.diagnostics.add(
                "SOURCE_ITEM_UNAVAILABLE",
                f"meeting page unavailable: {e}",
                entity="meeting_page",
                entity_id=meeting_page_uuid,
                severity="error",
            )
            out.mark_incomplete("meeting_page", str(e))
            return out

        # 2) события доски «Задачи»
        try:
            res = self.source.get_board_events(
                self.config.tasks_board_uuid, since=since, until=until
            )
            out.board_events = list(res.items)
            out.completeness["board_events_complete"] = bool(res.complete)
            if not res.complete:
                out.mark_incomplete("board_events", "history incomplete", pages=len(res.raw_pages))
        except SourceError as e:
            out.diagnostics.add(
                "SOURCE_UNAVAILABLE" if not hasattr(e, "diagnostic_code") else e.diagnostic_code,
                f"board events unavailable: {e}",
                severity="error",
            )
            out.mark_incomplete("board_events", str(e))
            out.completeness["board_events_complete"] = False  # Y5-fix
            out.board_events = []

        # 3) карточки: из событий + явно запрошенные
        uuids: list[str] = []
        for ev in out.board_events:
            if ev.task_uuid and ev.task_uuid not in uuids:
                uuids.append(ev.task_uuid)
        for uid in task_uuids or []:
            if uid not in uuids:
                uuids.append(uid)

        for uid in uuids:
            try:
                out.tasks[uid] = self.source.get_task(uid)
            except SourceError as e:
                # ошибка одной карточки не роняет остальные (ТЗ §10.2)
                out.diagnostics.add(
                    getattr(e, "diagnostic_code", "SOURCE_ITEM_UNAVAILABLE"),
                    f"task {uid} unavailable: {e}",
                    entity="task",
                    entity_id=uid,
                )
                out.completeness.setdefault("tasks_incomplete", []).append(uid)
        # 4) истории карточек
        if include_histories:
            for uid in list(out.tasks):
                try:
                    hres = self.source.get_task_history(uid)
                    out.task_histories[uid] = list(hres.items)
                    if not hres.complete:
                        out.completeness.setdefault("task_histories_incomplete", []).append(uid)
                except SourceError as e:
                    out.diagnostics.add(
                        getattr(e, "diagnostic_code", "SOURCE_ITEM_UNAVAILABLE"),
                        f"task history {uid} unavailable: {e}",
                        entity="task_history",
                        entity_id=uid,
                    )
                    out.completeness.setdefault("task_histories_incomplete", []).append(uid)

        # 5) стикеры (сверка конфигурации)
        try:
            sres = self.source.list_stickers()
            out.sticker_definitions = [
                {"uuid": s.uuid, "title": s.title, "values": list(s.values)} for s in sres.items
            ]
            out.completeness["stickers_complete"] = bool(sres.complete)
        except SourceError as e:
            out.diagnostics.add(
                getattr(e, "diagnostic_code", "SOURCE_UNAVAILABLE"),
                f"stickers unavailable: {e}",
            )

        # 6) повестка/активные колонки на момент сбора (ТЗ Q2 §4.2):
        # «Новые вопросы», «Перенос», открытые старые поручения — кандидаты
        # на проверку. Частично недоступный источник сохраняет полученное
        # и не считается полным.
        list_open = getattr(self.source, "list_open_tasks", None)
        if list_open is None:
            out.completeness["agenda_at_start_complete"] = False
        else:
            try:
                ores = list_open()
                out.agenda_at_start = {
                    t.uuid: {
                        "public_id": t.public_id,
                        "title": t.title,
                        "column_id": t.column_id,
                        "completed": t.completed,
                        "archived": t.archived,
                    }
                    for t in ores.items
                }
                out.agenda_at_start_complete = bool(ores.complete)
                out.completeness["agenda_at_start_complete"] = out.agenda_at_start_complete
                if not ores.complete:
                    out.completeness.setdefault("agenda_at_start_incomplete", True)
            except SourceError as e:
                out.agenda_at_start = {}
                out.agenda_at_start_complete = False
                out.completeness["agenda_at_start_complete"] = False
                out.completeness.setdefault("agenda_at_start_incomplete", True)
                out.mark_incomplete("agenda_at_start", str(e))

        return out

    def to_snapshot_payload(self, out: CollectedData) -> dict:
        """Подготовка payload'ов для SnapshotStore.build_snapshot."""
        tasks_payload = {uid: task_to_snapshot(t) for uid, t in out.tasks.items()}
        histories_payload = {
            uid: [event_to_snapshot(e) for e in evs] for uid, evs in out.task_histories.items()
        }
        events_payload = [event_to_snapshot(e) for e in out.board_events]
        page_payload = page_to_snapshot(out.meeting_page) if out.meeting_page else None
        errors_payload = [
            {k: v for k, v in e.items() if v is not None} for e in out.diagnostics.entries
        ]
        return {
            "meeting_page": page_payload,
            "board_events": events_payload,
            "tasks": tasks_payload,
            "task_histories": histories_payload,
            "sticker_definitions": out.sticker_definitions,
            "completeness": out.completeness,
            "errors": errors_payload,
            "time_metadata": dict(out.time_metadata),
            "agenda_at_start": dict(out.agenda_at_start),
        }
