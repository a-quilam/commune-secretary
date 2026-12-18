"""ТЗ Q2 §4.2: снимок повестки на момент сбора (agenda_at_start).

Объединение источников кандидатов: карточки повестки/активных колонок на
момент сбора; частично недоступный источник сохраняет полученное и не
выдаётся за полный.
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.yougile.collector import MeetingCollector
from commune_secretary.yougile.errors import SourceError
from commune_secretary.yougile.models import MeetingPage, Task
from commune_secretary.yougile.snapshot_source import SnapshotSource
from commune_secretary.yougile.snapshots import SnapshotStore


class _OpenTasksSource:
    """Источник с контролируемым list_open_tasks."""

    source_kind = "synthetic"

    def __init__(self, items, complete=True, error=None):
        self._items = items
        self._complete = complete
        self._error = error

    def list_open_tasks(self):
        if self._error is not None:
            raise self._error
        from commune_secretary.yougile.source import Result

        return Result(items=self._items, complete=self._complete)

    def get_meeting_page(self, page_uuid):
        return MeetingPage(page_uuid=page_uuid, title="Собрание 15.12.2026", content_markdown="# С")

    def get_board_events(self, board_uuid, since=None, until=None):
        from commune_secretary.yougile.source import Result

        return Result(items=[], complete=True)

    def get_task(self, task_uuid):
        raise SourceError(f"no task {task_uuid}")

    def get_task_history(self, task_uuid):
        raise SourceError(f"no history {task_uuid}")

    def list_stickers(self):
        from commune_secretary.yougile.models import StickerDefinition
        from commune_secretary.yougile.source import Result

        return Result(items=[StickerDefinition(uuid="st", title="Статус")], complete=True)


def _collector(src) -> MeetingCollector:
    return MeetingCollector(src, source_kind="synthetic", now_provider=lambda: datetime.now(UTC))


def test_collector_captures_agenda_at_start_with_completeness_flag():
    tasks = [
        Task(uuid="u1", public_id="RNDM-1", title="A", column_id="col-newq"),
        Task(uuid="u2", public_id="RNDM-2", title="B", column_id="col-work"),
    ]
    out = _collector(_OpenTasksSource(tasks, complete=True)).collect(meeting_page_uuid="pg")
    assert set(out.agenda_at_start) == {"u1", "u2"}
    assert out.agenda_at_start["u1"]["public_id"] == "RNDM-1"
    assert out.completeness["agenda_at_start_complete"] is True
    payload = _collector(_OpenTasksSource(tasks)).to_snapshot_payload(out)
    assert set(payload["agenda_at_start"]) == {"u1", "u2"}


def test_collector_partial_open_tasks_listing_is_not_complete():
    tasks = [Task(uuid="u1", public_id="RNDM-1", title="A")]
    out = _collector(_OpenTasksSource(tasks, complete=False)).collect(meeting_page_uuid="pg")
    # полученное сохранено, но полный список не выдаётся за полный
    assert out.agenda_at_start == {"u1": out.agenda_at_start["u1"]}
    assert out.completeness["agenda_at_start_complete"] is False
    assert out.completeness.get("agenda_at_start_incomplete") is True


def test_collector_open_tasks_error_keeps_flag_false():
    out = _collector(_OpenTasksSource([], error=SourceError("boom"))).collect(meeting_page_uuid="pg")
    assert out.agenda_at_start == {}
    assert out.completeness["agenda_at_start_complete"] is False
    assert any(e["code"] == "agenda_at_start" for e in out.diagnostics.entries)


def test_collector_without_list_open_tasks_marks_incomplete():
    src = _OpenTasksSource([])
    src.list_open_tasks = None  # адаптер без метода: getattr вернёт None
    out = _collector(src).collect(meeting_page_uuid="pg")
    assert out.completeness["agenda_at_start_complete"] is False


def _snapshot_with_extra(extra):
    return {
        "schema_version": "1.0",
        "adapter_version": "0.2.0-alpha1",
        "source_kind": "synthetic",
        "created_at_utc": "2026-12-16T12:00:00+00:00",
        "timezone": "Europe/Moscow",
        "config": {},
        "meeting": {"date": "2026-12-15", "page": None},
        "board_events": [],
        "tasks": {"u9": {"public_id": "RNDM-9", "title": "T", "completed": False}},
        "task_histories": {},
        "sticker_definitions": [],
        "completeness": {},
        "errors": [],
        "extra": extra,
    }


def test_snapshot_source_reads_agenda_at_start(tmp_path):
    store = SnapshotStore(tmp_path)
    path = store.save(
        _snapshot_with_extra(
            {
                "agenda_at_start": {"u1": {"public_id": "RNDM-1", "title": "A", "column_id": "c"}},
                "agenda_at_start_complete": True,
            }
        )
    )
    src = SnapshotSource.from_file(path)
    res = src.list_open_tasks()
    assert [t.uuid for t in res.items] == ["u1"]
    assert res.complete is True


def test_snapshot_source_legacy_open_tasks_is_not_complete(tmp_path):
    store = SnapshotStore(tmp_path)
    path = store.save(_snapshot_with_extra({}))
    src = SnapshotSource.from_file(path)
    res = src.list_open_tasks()
    assert res.complete is False  # старый снимок: срез повестки отсутствует
