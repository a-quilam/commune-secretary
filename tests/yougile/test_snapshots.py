"""Тесты снимков: сериализация, checksum, секреты, версии (ТЗ §31.2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from commune_secretary.yougile.errors import (
    SnapshotChecksumMismatchError,
    SnapshotSchemaUnsupportedError,
)
from commune_secretary.yougile.snapshots import (
    SnapshotStore,
    assert_no_secrets,
    content_sha256,
)


def _sample(kind="synthetic"):
    return {
        "schema_version": "1.0",
        "adapter_version": "0.2.0-alpha1",
        "source_kind": kind,
        "meeting": {
            "date": "2026-12-15",
            "page": {"page_uuid": "p1", "title": "Собрание 15.12.2026"},
        },
        "board_events": [{"event_id": "e1"}],
        "tasks": {},
        "task_histories": {},
        "sticker_definitions": [],
        "completeness": {},
        "errors": [],
    }


def test_snapshot_roundtrip_checksum(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    snap = store.build_snapshot(
        source_kind="synthetic",
        meeting_date="2026-12-15",
        config_payload={"x": 1},
        meeting_page={"page_uuid": "p"},
        board_events=[],
        tasks={},
        task_histories={},
        sticker_definitions=[],
        completeness={},
        errors=[],
    )
    path = store.save(snap, meeting_date="2026-12-15")
    loaded = store.load(path)
    assert loaded["source_kind"] == "synthetic"
    assert loaded["content_sha256"] == content_sha256(
        {k: v for k, v in loaded.items() if k != "content_sha256"}
    )


def test_snapshot_tamper_detected(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    snap = _sample()
    content = {k: v for k, v in snap.items() if k != "content_sha256"}
    snap["content_sha256"] = content_sha256(content)
    path = store.save(snap)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["board_events"] = [{"event_id": "tampered"}]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SnapshotChecksumMismatchError):
        store.load(path)


def test_snapshot_unsupported_schema(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    snap = _sample()
    snap["schema_version"] = "9.9"
    snap["content_sha256"] = ""
    path = store.save(snap)
    with pytest.raises(SnapshotSchemaUnsupportedError):
        store.load(path)


def test_snapshot_no_overwrite_same_content(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    snap = _sample()
    p1 = store.save(snap)
    p2 = store.save(snap)
    assert p1 == p2


def test_snapshot_different_content_new_file(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    a = _sample()
    b = _sample()
    b["meeting"]["date"] = "2026-12-22"
    p1 = store.save(a)
    p2 = store.save(b)
    assert p1 != p2


def test_snapshot_replay_from_file(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    snap = _sample()
    snap["tasks"] = {"u1": {"public_id": "RNDM-1", "title": "T", "completed": False}}
    path = store.save(snap)
    from commune_secretary.yougile.snapshot_source import SnapshotSource

    src = SnapshotSource.from_file(path)
    t = src.get_task("u1")
    assert t.public_id == "RNDM-1"


def test_snapshot_marks_source_kind(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    real = store.build_snapshot(
        source_kind="real_yougile",
        meeting_date=None,
        config_payload={},
        meeting_page=None,
        board_events=[],
        tasks={},
        task_histories={},
        sticker_definitions=[],
        completeness={},
        errors=[],
    )
    assert real["source_kind"] == "real_yougile"


def test_assert_no_secrets_detects_tokens():
    snap = {"config": {"token": "abc"}, "nested": {"authorization": "Bearer xyz"}}
    leaks = assert_no_secrets(snap)
    assert any("token" in p for p in leaks) and any("authorization" in p for p in leaks)


def test_assert_no_secrets_clean():
    assert assert_no_secrets(_sample()) == []


def test_snapshot_replay_reconstruction_identical(tmp_path: Path):
    """ТЗ §11.3: повторная обработка одного снимка даёт одинаковый результат."""
    from commune_secretary.experimental.fixtures import synthetic_meeting_snapshot
    from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
    from commune_secretary.yougile.snapshot_source import SnapshotSource

    store = SnapshotStore(tmp_path)
    path = store.save(synthetic_meeting_snapshot())
    results = []
    for _ in range(2):
        src = SnapshotSource.from_file(path)
        page = src.get_meeting_page("page-syn-1")
        out = MeetingBuilder().build(
            BuildInput(
                page=page,
                meeting_date="2026-12-15",
                board_events=list(src.get_board_events("").items),
                tasks={uid: src.get_task(uid) for uid in ["task-100", "task-200"]},
                task_histories={
                    "task-100": list(src.get_task_history("task-100").items),
                    "task-200": list(src.get_task_history("task-200").items),
                },
                data_origin="synthetic",
            )
        )
        results.append(out)
    a, b = results
    assert [q.card.task_uuid for q in a.model.questions] == [
        q.card.task_uuid for q in b.model.questions
    ]
    assert [q.decision_kind.value for q in a.model.questions] == [
        q.decision_kind.value for q in b.model.questions
    ]
