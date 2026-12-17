"""Y3c: naive-штампы JSON-снимка читаются в зоне источника, aware не меняются."""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.yougile.snapshot_source import SnapshotSource


def _snapshot(task: dict, *, timezone: str | None = "Europe/Moscow") -> dict:
    snap = {
        "schema_version": 1,
        "source_kind": "synthetic",
        "meeting": {"date": "2026-12-15", "page": None},
        "board_events": [],
        "tasks": {"t1": task},
        "task_histories": {},
        "sticker_definitions": [],
        "completeness": {},
        "errors": [],
    }
    if timezone is not None:
        snap["timezone"] = timezone
    return snap


def test_naive_created_at_read_in_source_timezone() -> None:
    src = SnapshotSource(_snapshot({"public_id": 1, "created_at": "2026-12-15T22:21:01"}))
    task = src.get_task("t1")
    assert task.created_at is not None
    assert task.created_at.tzinfo is not None
    assert task.created_at.utcoffset().total_seconds() == 3 * 3600
    assert task.created_at.replace(tzinfo=None) == datetime(2026, 12, 15, 22, 21, 1)


def test_aware_created_at_unchanged() -> None:
    src = SnapshotSource(_snapshot({"public_id": 1, "created_at": "2026-12-15T19:21:01+00:00"}))
    task = src.get_task("t1")
    assert task.created_at == datetime(2026, 12, 15, 19, 21, 1, tzinfo=UTC)
    assert task.created_at.utcoffset().total_seconds() == 0


def test_naive_event_timestamp_read_in_source_timezone() -> None:
    snap = _snapshot({"public_id": 1})
    snap["board_events"] = [
        {"event_id": "e1", "timestamp": "2026-12-15T10:00:00", "event_type": "unknown"}
    ]
    src = SnapshotSource(snap)
    (ev,) = src.get_board_events("b").items
    assert ev.timestamp.tzinfo is not None
    assert ev.timestamp.utcoffset().total_seconds() == 3 * 3600


def test_fallback_to_config_naive_timezone_when_snapshot_has_no_zone() -> None:
    snap = _snapshot({"public_id": 1, "created_at": "2026-12-15T22:21:01"}, timezone=None)
    src = SnapshotSource(snap)  # YouGileConfig.naive_timezone = "Europe/Moscow"
    task = src.get_task("t1")
    assert task.created_at.tzinfo is not None
    assert task.created_at.utcoffset().total_seconds() == 3 * 3600


def test_unresolvable_snapshot_zone_falls_back_to_config() -> None:
    snap = _snapshot({"public_id": 1, "created_at": "2026-12-15T22:21:01"})
    snap["timezone"] = "Europe/Nowhere"
    task = SnapshotSource(snap).get_task("t1")
    assert task.created_at.tzinfo is not None
    assert task.created_at.utcoffset().total_seconds() == 3 * 3600
