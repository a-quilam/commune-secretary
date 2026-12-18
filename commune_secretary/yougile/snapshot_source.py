"""SnapshotSource — источник из сохранённых JSON-снимков (ТЗ §10, §11).

Воспроизводимая обработка: тот же снимок + та же версия алгоритма = тот же
результат. Снимок проверяется по контрольной сумме и версии схемы. Ничего не
знает о сети.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .config import SourceDiagnostics, YouGileConfig
from .errors import ItemUnavailableError
from .links import make_url_builder
from .models import BoardEvent, EventType, MeetingPage, StickerDefinition, Task
from .snapshots import SNAPSHOT_SCHEMA_VERSION, SnapshotStore
from .source import BaseSource, Result, RetryPolicy, _resolve_tz
from .timeparse import parse_api_datetime

# Снимки этих видов без time_metadata — старые (до Q1): зона представления
# метаданных не подтверждена; зависимые поля пересчитываются по абсолютным
# событиям, а не принимаются молча (ТЗ Q1 §C).
_LEGACY_SOURCE_KINDS = frozenset({"real_yougile", "normalized_real"})


class SnapshotSource(BaseSource):
    """Источник данных из файла снимка."""

    def __init__(
        self, snapshot: dict, config: YouGileConfig | None = None, retry: RetryPolicy | None = None
    ):
        super().__init__(retry)
        self.snapshot = snapshot
        self.config = config or YouGileConfig()
        self.diagnostics = SourceDiagnostics()
        meta = self.snapshot.get("time_metadata")
        self.time_metadata: dict | None = meta if isinstance(meta, dict) else None
        kind = str(self.snapshot.get("source_kind") or "")
        self.is_legacy_time = self.time_metadata is None and kind in _LEGACY_SOURCE_KINDS
        if self.is_legacy_time:
            # Q1 §C: старый снимок — ранее ошибочно размеченное время не
            # принимается молча; событие абсолютного времени авторитетнее.
            self.diagnostics.add(
                "LEGACY_SOURCE_TIMEZONE_UNVERIFIED",
                "snapshot predates Q1 time metadata; source timezone is unverified",
                severity="warning",
                impact="naive/assumed stamps are not silently trusted;"
                " dependent fields are recomputed from absolute events when available",
                remediation="re-capture the snapshot or record time_metadata"
                " with a verified source_naive_timezone",
            )
        # Y3c/Q1: naive-штампы снимка читаются только в подтверждённой зоне;
        # aware-штампы не меняются.
        spec = self._naive_zone_spec()
        self._naive_tz = _resolve_tz(spec) if spec else None
        self._events: list[BoardEvent] = []
        for raw in self.snapshot.get("board_events", []):
            self._events.append(_event_from_snapshot(raw, self._naive_tz))
        self._tasks: dict[str, Task] = {}
        # Q3 §A: единый построитель ссылок; при заданной team_base сохранённые
        # ссылки перевалидируются при каждом чтении (фиктивные не проходят)
        self._url_builder = make_url_builder(self.config.team_base)
        for uid, raw in (self.snapshot.get("tasks") or {}).items():
            t = _task_from_snapshot(uid, raw, self._naive_tz)
            if self.config.team_base:
                t.url = self._url_builder(raw)
            self._tasks[uid] = t
        self._histories: dict[str, list[BoardEvent]] = {}
        for uid, raws in (self.snapshot.get("task_histories") or {}).items():
            self._histories[uid] = [_event_from_snapshot(r, self._naive_tz) for r in raws]
        page = self.snapshot.get("meeting", {}).get("page")
        self._page: MeetingPage | None = _page_from_snapshot(page, self._naive_tz) if page else None
        self.source_kind = kind or "unknown"
        if self.is_legacy_time:
            self._recalc_stamps_from_events()

    def _naive_zone_spec(self) -> str | None:
        """Подтверждённая зона naive-штампов снимка (ТЗ Q1 §C).

        Новый снимок: зона из time_metadata, и только если её provenance не
        «unverified». Старый реальный снимок: ранее заявленная зона не
        подтверждена — naive-штампы остаются неизвестными. Прочие снимки
        (синтетические фикстуры с явно заявленной зоной) — прежний контракт.
        """
        if self.time_metadata is not None:
            provenance = str(self.time_metadata.get("timezone_provenance") or "unverified")
            if provenance == "unverified":
                return None
            spec = self.time_metadata.get("source_naive_timezone")
            return str(spec) if spec else None
        if self.is_legacy_time:
            return None
        return str(self.snapshot.get("timezone") or "") or None

    def _recalc_stamps_from_events(self) -> None:
        """Пересчёт зависимых штампов карточек из абсолютных событий (Q1 §C).

        Достоверные add/done события авторитетнее снимка: earliest add ->
        created_at, последний done -> completed_at. Штампы без доказательств
        остаются как есть (aware) или None (naive без подтверждённой зоны).
        """
        created_ev: dict[str, datetime] = {}
        done_ev: dict[str, datetime] = {}
        all_events = self._events + [e for evs in self._histories.values() for e in evs]
        for ev in all_events:
            if ev.timestamp is None or not ev.task_uuid:
                continue
            uid = ev.task_uuid
            if ev.event_type == EventType.TASK_CREATED:
                known = created_ev.get(uid)
                if known is None or ev.timestamp < known:
                    created_ev[uid] = ev.timestamp
            elif ev.event_type == EventType.TASK_COMPLETED:
                known = done_ev.get(uid)
                if known is None or ev.timestamp > known:
                    done_ev[uid] = ev.timestamp
        for uid, task in self._tasks.items():
            if uid in created_ev:
                task.created_at = created_ev[uid]
            if uid in done_ev:
                task.completed_at = done_ev[uid]

    @classmethod
    def from_file(cls, path: str | Path, **kwargs: Any) -> SnapshotSource:
        store = SnapshotStore(Path(path).parent)
        snap = store.load(path, supported_versions=(SNAPSHOT_SCHEMA_VERSION,))
        return cls(snap, **kwargs)

    @property
    def meeting_date(self) -> str | None:
        return self.snapshot.get("meeting", {}).get("date")

    # ==== Контракт YouGileSource ====

    def get_project_structure(self) -> dict:
        return self.snapshot.get("config") or {}

    def list_meeting_pages(self) -> Result:
        if self._page is None:
            return Result(items=[], raw_pages=[])
        return Result(items=[self._page], raw_pages=[self.snapshot.get("meeting", {})])

    def get_meeting_page(self, page_uuid: str) -> MeetingPage:
        if self._page is None or self._page.page_uuid != page_uuid:
            raise ItemUnavailableError(f"page {page_uuid} not in snapshot", item_id=page_uuid)
        return self._page

    def get_board_events(
        self, board_uuid: str, since: datetime | None = None, until: datetime | None = None
    ) -> Result:
        items = [e for e in self._events if _in_range(e.timestamp, since, until)]
        items.sort(key=BoardEvent.sort_key)
        return Result(items=items, complete=True, raw_pages=[])

    def get_task_history(self, task_uuid: str) -> Result:
        if task_uuid not in self._histories:
            raise ItemUnavailableError(f"no history for {task_uuid} in snapshot", item_id=task_uuid)
        items = sorted(self._histories[task_uuid], key=BoardEvent.sort_key)
        return Result(items=items, complete=True, raw_pages=[])

    def get_task(self, task_uuid: str) -> Task:
        if task_uuid not in self._tasks:
            raise ItemUnavailableError(f"task {task_uuid} not in snapshot", item_id=task_uuid)
        return self._tasks[task_uuid]

    def list_open_tasks(self) -> Result:
        # Q2 §4.2: снимок повестки на момент сбора, если он сохранён
        extra = self.snapshot.get("extra") or {}
        agenda = extra.get("agenda_at_start")
        if isinstance(agenda, dict) and agenda:
            items = [
                Task(
                    uuid=uid,
                    public_id=v.get("public_id"),
                    title=v.get("title"),
                    column_id=v.get("column_id"),
                    completed=v.get("completed"),
                    archived=v.get("archived"),
                )
                for uid, v in agenda.items()
                if isinstance(v, dict)
            ]
            if self.config.team_base:
                # Q3 §A: тот же построитель ссылок, что и для протокола
                for t, (_, v) in zip(items, agenda.items(), strict=False):
                    t.url = self._url_builder({"public_id": v.get("public_id")})
            # флаг полноты: отсутствующий флаг не считается полным списком
            return Result(items=items, complete=bool(extra.get("agenda_at_start_complete")))
        items = [t for t in self._tasks.values() if t.completed is False and t.archived is not True]
        return Result(items=items, complete=False, raw_pages=[])

    def list_stickers(self) -> Result:
        items = [
            StickerDefinition(uuid=s["uuid"], title=s["title"])
            for s in self.snapshot.get("sticker_definitions", [])
        ]
        return Result(items=items, complete=True, raw_pages=[])


def _in_range(ts: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if ts is None:
        return True  # события без времени не отбрасываются молча; классификация учтёт
    if since is not None and ts < since:
        return False
    return not (until is not None and ts > until)


def _parse_ts(v: str, tz: Any = None) -> datetime | None:
    """ISO-штамп снимка через общий нормализатор (ТЗ Q1 §A).

    Aware-строка -> UTC; naive — только в подтверждённой зоне источника (tz),
    иначе None (зона не угадывается). Некорректная дата -> None.
    """
    dt, _code = parse_api_datetime(str(v), verified_tz=tz)
    return dt


def _event_from_snapshot(raw: dict, tz: Any = None) -> BoardEvent:
    from .models import EventType

    ts = raw.get("timestamp")
    return BoardEvent(
        event_id=raw.get("event_id"),
        timestamp=_parse_ts(ts, tz) if ts else None,
        task_uuid=raw.get("task_uuid"),
        task_public_id=raw.get("task_public_id"),
        event_type=EventType(raw.get("event_type") or "unknown"),
        previous_column_id=raw.get("previous_column_id"),
        new_column_id=raw.get("new_column_id"),
        previous_value=raw.get("previous_value"),
        new_value=raw.get("new_value"),
        source=raw.get("source"),
        raw_event=raw.get("raw_event"),
    )


def _task_from_snapshot(uid: str, raw: dict, tz: Any = None) -> Task:

    t = Task(uuid=uid)
    t.public_id = raw.get("public_id")
    t.title = raw.get("title")
    t.description = raw.get("description")
    t.column_id = raw.get("column_id")
    t.completed = raw.get("completed")
    t.archived = raw.get("archived")
    t.deleted = bool(raw.get("deleted"))
    t.assignee_user_ids = tuple(raw.get("assignee_user_ids") or ())
    t.stickers = dict(raw.get("stickers") or {})
    for attr in ("created_at", "updated_at"):
        v = raw.get(attr)
        if v:
            setattr(t, attr, _parse_ts(v, tz))
    t.url = raw.get("url")
    t.raw = raw.get("raw")
    return t


def _page_from_snapshot(raw: dict, tz: Any = None) -> MeetingPage:

    p = MeetingPage(page_uuid=raw.get("page_uuid") or "")
    p.title = raw.get("title")
    p.content_markdown = raw.get("content_markdown")
    for attr in ("created_at", "updated_at"):
        v = raw.get(attr)
        if v:
            setattr(p, attr, _parse_ts(v, tz))
    p.raw = raw.get("raw")
    return p
