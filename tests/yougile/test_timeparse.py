"""Q1: три вида времени — event_time, parse_api_datetime, снимки (ТЗ Q1 §E).

Синтетические данные; сеть не вызывается; время процесса не используется.
"""

from __future__ import annotations

import json
import time as time_mod
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from commune_secretary.yougile.collector import MeetingCollector
from commune_secretary.yougile.config import YouGileConfig
from commune_secretary.yougile.models import MeetingPage
from commune_secretary.yougile.snapshot_source import SnapshotSource
from commune_secretary.yougile.snapshots import SnapshotStore
from commune_secretary.yougile.source import Result, normalize_event, normalize_task
from commune_secretary.yougile.timeparse import (
    EVENT_TIME_CONFLICT,
    NAIVE_SOURCE_TIME_AMBIGUOUS,
    NAIVE_SOURCE_TIME_UNVERIFIED,
    TIME_ALGORITHM_VERSION,
    event_time,
    parse_api_datetime,
)

# Контрольная пара (ТЗ Q1, §1 контекста и §E.1): createdAt "2026-12-15 22:21:01"
# соответствует событию add с timestamp -> 2026-12-15T21:21:01.907Z,
# т.е. представление API — +01:00, а не +03:00.
CONTROL_PAIR_MS = (
    datetime(2026, 12, 15, 21, 21, 1, 907000, tzinfo=UTC) - datetime(1970, 1, 1, tzinfo=UTC)
) // timedelta(milliseconds=1)


# ==== E.1: подтверждённый offset ====


def test_control_pair_naive_with_verified_offset_to_utc_and_msk():
    dt, code = parse_api_datetime("2026-12-15 22:21:01", verified_tz="+01:00")
    assert code is None
    assert dt.astimezone(UTC) == datetime(2026, 12, 15, 21, 21, 1, tzinfo=UTC)
    msk = dt.astimezone(ZoneInfo("Europe/Moscow"))
    assert (msk.month, msk.day, msk.hour, msk.minute, msk.second) == (12, 16, 0, 21, 1)


def test_control_pair_event_and_metadata_agree():
    raw = {"timestamp": CONTROL_PAIR_MS, "dateTime": "2026-12-15T22:21:01.907+01:00"}
    dt, code = event_time(raw)
    assert code is None
    assert dt == datetime(2026, 12, 15, 21, 21, 1, 907000, tzinfo=UTC)


# ==== E.2: naive без подтверждённой зоны ====


def test_naive_without_verified_zone_is_none_with_code():
    dt, code = parse_api_datetime("2026-12-15 22:21:01")
    assert dt is None
    assert code == NAIVE_SOURCE_TIME_UNVERIFIED
    # тот же штамп карточки через нормализацию
    t = normalize_task({"id": "u", "createdAt": "2026-12-15 22:21:01"})
    assert t.created_at is None


def test_naive_dateTime_of_event_is_not_guessed():
    dt, code = event_time({"dateTime": "2026-12-15T22:21:01"})
    assert dt is None
    assert code == NAIVE_SOURCE_TIME_UNVERIFIED


# ==== E.3: event_time ====


def test_event_time_exact_ms_preserved():
    dt, code = event_time({"timestamp": CONTROL_PAIR_MS})
    assert code is None
    assert dt == datetime(2026, 12, 15, 21, 21, 1, 907000, tzinfo=UTC)


def test_event_time_offset_datetime_without_timestamp():
    dt, code = event_time({"dateTime": "2026-12-15T22:21:01+01:00"})
    assert code is None
    assert dt.astimezone(UTC) == datetime(2026, 12, 15, 21, 21, 1, tzinfo=UTC)


def test_event_time_conflict_prefers_timestamp_with_code():
    raw = {"timestamp": CONTROL_PAIR_MS, "dateTime": "2026-12-15T23:21:01+01:00"}
    dt, code = event_time(raw)
    assert dt == datetime(2026, 12, 15, 21, 21, 1, 907000, tzinfo=UTC)
    assert code == EVENT_TIME_CONFLICT
    ev = normalize_event(raw, "test")
    assert ev.timestamp == dt
    assert ev.diagnostic_code == EVENT_TIME_CONFLICT


def test_event_time_deviation_within_2s_is_not_conflict():
    raw = {"timestamp": CONTROL_PAIR_MS, "dateTime": "2026-12-15T22:21:02+01:00"}
    _dt, code = event_time(raw)
    assert code is None


def test_event_time_invalid_values_are_none():
    assert event_time({}) == (None, None)
    assert event_time({"timestamp": "junk"}) == (None, None)
    assert event_time({"timestamp": 1.5}) == (None, None)  # float не интерпретируется угадыванием
    assert event_time({"dateTime": "2026-12-15T99:99+01:00"}) == (None, None)
    assert event_time({"timestamp": "2026-12-15T22:21:01"}) == (None, None)  # naive строка


def test_event_time_bool_is_not_timestamp():
    assert event_time({"timestamp": True}) == (None, None)
    dt, _code = event_time({"timestamp": False, "dateTime": "2026-12-15T22:21:01+01:00"})
    assert dt is not None  # bool игнорируется, dateTime используется


# ==== E.4: независимость от TZ процесса ====


def _set_process_tz(monkeypatch, name: str) -> None:
    monkeypatch.setenv("TZ", name)
    if hasattr(time_mod, "tzset"):
        time_mod.tzset()


def test_process_tz_does_not_change_results(monkeypatch):
    raw = {"timestamp": CONTROL_PAIR_MS, "dateTime": "2026-12-15T22:21:01+01:00"}
    naive = "2026-12-15 22:21:01"
    results = []
    for tz in ("America/New_York", "Europe/Moscow", "UTC"):
        _set_process_tz(monkeypatch, tz)
        results.append(
            (
                event_time(raw),
                parse_api_datetime(naive, verified_tz="+01:00"),
                parse_api_datetime(naive),
                normalize_task({"id": "u", "createdAt": naive}).created_at,
            )
        )
    assert all(r == results[0] for r in results)


def test_verified_fixed_offset_has_no_summer_shift():
    # подтверждение для декабря (+01:00) не распространяется на лето:
    # фиксированное смещение не имеет переходов на летнее время
    dt, code = parse_api_datetime("2026-06-15 12:00:00", verified_tz="+01:00")
    assert code is None
    assert dt.utcoffset() == timedelta(hours=1)
    assert dt.astimezone(UTC).hour == 11


# ==== E.5: DST-двусмысленность/несуществующее время ====


def test_nonexistent_and_ambiguous_local_times_rejected():
    # Europe/Berlin 2026: переход 29.03 02:00->03:00 и 25.10 03:00->02:00
    dt, code = parse_api_datetime("2026-03-29 02:30:00", verified_tz="Europe/Berlin")
    assert dt is None
    assert code == NAIVE_SOURCE_TIME_AMBIGUOUS
    dt2, code2 = parse_api_datetime("2026-10-25 02:30:00", verified_tz="Europe/Berlin")
    assert dt2 is None
    assert code2 == NAIVE_SOURCE_TIME_AMBIGUOUS


def test_invalid_date_string_is_none_without_code():
    assert parse_api_datetime("2026-13-45 99:99:99") == (None, None)
    assert parse_api_datetime("") == (None, None)
    assert parse_api_datetime(None) == (None, None)


# ==== E.9: старый снимок ====


def _legacy_snapshot() -> dict:
    """Синтетический аналог реального снимка до Q1 (ТЗ Q1 §C/§E.9).

    Заявленная зона Europe/Moscow не подтверждена: created_at размечен
    +03:00, но контрольная пара показывает +01:00. В raw_event есть
    абсолютные timestamp событий.
    """
    return {
        "schema_version": "1.0",
        "adapter_version": "0.1",
        "source_kind": "real_yougile",
        "created_at_utc": "2026-12-16T10:00:00+00:00",
        "timezone": "Europe/Moscow",
        "meeting": {"date": "2026-12-15", "page": None},
        "board_events": [
            {
                "event_id": "e1",
                "timestamp": "2026-12-15T21:21:01.907000+00:00",
                "task_uuid": "u1",
                "event_type": "task_created",
                "raw_event": {
                    "timestamp": CONTROL_PAIR_MS,
                    "dateTime": "2026-12-15T22:21:01.907+01:00",
                },
            },
            {
                "event_id": "e2",
                "timestamp": "2026-12-15T21:30:00+00:00",
                "task_uuid": "u1",
                "event_type": "task_completed",
                "raw_event": {"timestamp": 1797370200000},
            },
        ],
        "tasks": {
            "u1": {
                "public_id": "RNDM-1",
                "title": "T",
                "created_at": "2026-12-15T22:21:01+03:00",  # ошибочная разметка +03:00
                "raw": {"createdAt": "2026-12-15 22:21:01", "completeAt": "2026-12-15 23:30:00"},
            },
            "u2": {
                "public_id": "RNDM-2",
                "created_at": "2026-12-15T22:00:00",  # naive без доказательств
                "raw": {},
            },
        },
        "task_histories": {"u1": []},
        "sticker_definitions": [],
        "completeness": {},
        "errors": [],
    }


def test_legacy_snapshot_code_recalc_and_file_untouched(tmp_path: Path):
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(_legacy_snapshot(), ensure_ascii=False), encoding="utf-8")
    before = path.read_bytes()
    mtime_before = path.stat().st_mtime_ns

    src = SnapshotSource.from_file(path)
    assert any(d["code"] == "LEGACY_SOURCE_TIMEZONE_UNVERIFIED" for d in src.diagnostics.entries)
    # зависимые поля пересчитаны из абсолютных событий, не из +03:00-разметки
    task = src.get_task("u1")
    assert task.created_at == datetime(2026, 12, 15, 21, 21, 1, 907000, tzinfo=UTC)
    assert task.completed_at == datetime(2026, 12, 15, 21, 30, 0, tzinfo=UTC)
    # исходные сырые метаданные сохранены
    assert task.raw["createdAt"] == "2026-12-15 22:21:01"
    # карточка без доказательств: ошибочно размеченное время не принято молча
    assert src.get_task("u2").created_at is None
    # файл снимка не изменён
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == mtime_before


def test_fresh_snapshot_with_metadata_is_not_legacy(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    meta = {
        "source_naive_timezone": "+01:00",
        "timezone_provenance": "control_pairs",
        "timezone_verified_range": None,
        "captured_at": "2026-12-16T12:00:00+00:00",
        "time_algorithm_version": TIME_ALGORITHM_VERSION,
    }
    snap = store.build_snapshot(
        source_kind="real_yougile",
        meeting_date="2026-12-15",
        config_payload={},
        meeting_page=None,
        board_events=[],
        tasks={},
        task_histories={},
        sticker_definitions=[],
        completeness={},
        errors=[],
        time_metadata=meta,
    )
    saved = store.save(snap, meeting_date="2026-12-15")
    src = SnapshotSource.from_file(saved)
    assert src.is_legacy_time is False
    assert src.diagnostics.entries == []
    assert src.time_metadata == meta


# ==== E.10: сборка снимка MeetingCollector ====


class _FakeSource:
    source_kind = "synthetic"

    def __init__(self, naive_tz):
        self.config = YouGileConfig(
            source_naive_timezone=naive_tz,
            source_naive_timezone_provenance="control_pairs" if naive_tz else "unverified",
        )

    def get_meeting_page(self, page_uuid):
        return MeetingPage(page_uuid=page_uuid, title="Собрание 15.12.2026")

    def get_board_events(self, board_uuid, since=None, until=None):
        return Result(items=[], complete=True)

    def get_task(self, uid):
        return normalize_task(
            {
                "id": uid,
                "title": "T",
                "createdAt": "2026-12-15 22:21:01",  # контрольная пара
                "completeAt": "2026-12-15 23:21:01",
            },
            naive_tz=self.config.source_naive_timezone,
        )

    def list_stickers(self):
        return Result(items=[], complete=True)


def test_collector_records_time_metadata_and_respects_zone():
    frozen = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    for naive_tz, provenance in ((None, "unverified"), ("+01:00", "control_pairs")):
        src = _FakeSource(naive_tz)
        collector = MeetingCollector(
            src, config=src.config, source_kind="synthetic", now_provider=lambda: frozen
        )
        out = collector.collect(meeting_page_uuid="p1", task_uuids=["u1"], include_histories=False)
        # метаданные зоны на месте
        assert out.time_metadata["source_naive_timezone"] == naive_tz
        assert out.time_metadata["timezone_provenance"] == provenance
        assert out.time_metadata["timezone_verified_range"] is None
        assert out.time_metadata["captured_at"] == frozen.isoformat()
        assert out.time_metadata["time_algorithm_version"] == TIME_ALGORITHM_VERSION
        task = out.tasks["u1"]
        if naive_tz is None:
            assert task.created_at is None  # naive без подтверждения — None
        else:
            # с подтверждённым offset — правильное время (контрольная пара)
            assert task.created_at.astimezone(UTC) == datetime(2026, 12, 15, 21, 21, 1, tzinfo=UTC)
        payload = collector.to_snapshot_payload(out)
        assert payload["time_metadata"] == out.time_metadata
