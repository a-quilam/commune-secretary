"""SnapshotSource — источник из сохранённых JSON-снимков (ТЗ §10, §11).

Воспроизводимая обработка: тот же снимок + та же версия алгоритма = тот же
результат. Снимок проверяется по контрольной сумме и версии схемы. Ничего не
знает о сети.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .config import YouGileConfig
from .errors import ItemUnavailableError
from .models import BoardEvent, MeetingPage, StickerDefinition, Task
from .snapshots import SNAPSHOT_SCHEMA_VERSION, SnapshotStore
from .source import BaseSource, Result, RetryPolicy, _resolve_tz


class SnapshotSource(BaseSource):
    """Источник данных из файла снимка."""

    def __init__(
        self, snapshot: dict, config: YouGileConfig | None = None, retry: RetryPolicy | None = None
    ):
        super().__init__(retry)
        self.snapshot = snapshot
        self.config = config or YouGileConfig()
        # Y3c: naive-штампы снимка читаются в зоне источника — из снимка,
        # иначе из конфига; aware-штампы не меняются.
        spec = str(self.snapshot.get("timezone") or "")
        self._naive_tz = (_resolve_tz(spec) if spec else None) or _resolve_tz(
            self.config.naive_timezone
        )
        self._events: list[BoardEvent] = []
        for raw in self.snapshot.get("board_events", []):
            self._events.append(_event_from_snapshot(raw, self._naive_tz))
        self._tasks: dict[str, Task] = {}
        for uid, raw in (self.snapshot.get("tasks") or {}).items():
            self._tasks[uid] = _task_from_snapshot(uid, raw, self._naive_tz)
        self._histories: dict[str, list[BoardEvent]] = {}
        for uid, raws in (self.snapshot.get("task_histories") or {}).items():
            self._histories[uid] = [_event_from_snapshot(r, self._naive_tz) for r in raws]
        page = self.snapshot.get("meeting", {}).get("page")
        self._page: MeetingPage | None = _page_from_snapshot(page, self._naive_tz) if page else None
        self.source_kind = str(self.snapshot.get("source_kind") or "unknown")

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
        items = [t for t in self._tasks.values() if t.completed is False and t.archived is not True]
        return Result(items=items, complete=True, raw_pages=[])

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


def _parse_ts(v: str, tz: Any = None) -> datetime:
    """ISO-штамп: строка без зоны трактуется в зоне источника (tz), с зоной — как есть."""
    dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if dt.tzinfo is None and tz is not None:
        dt = dt.replace(tzinfo=tz)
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
