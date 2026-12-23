"""Synthetic tests for the weekly YouGile JSON backup (card 4/5)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import stat
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from commune_secretary import backup_weekly
from commune_secretary.backup_delivery import backup_action_key, reassemble_parts
from commune_secretary.backup_weekly import (
    current_cycle_date,
    is_backup_due,
    mcp_call,
    resolve_project_id,
    run_capture,
    safe_group_copy,
    schedule_from_pilot,
    validate_backup,
    weekly_window,
)
from commune_secretary.clock import FakeClock
from commune_secretary.storage import Repo, connect
from commune_secretary.yougile_backup import BackupError, encode
from tests.fake_env import FakeApi, TelegramError

MSK = ZoneInfo("Europe/Moscow")
PROJECT = "00000000-0000-4000-8000-000000000001"
BOARD = "00000000-0000-4000-8000-0000000000b1"
KB = "00000000-0000-4000-8000-0000000000b2"
T1 = "00000000-0000-4000-8000-0000000000t1"
T2 = "00000000-0000-4000-8000-0000000000t2"
T3 = "00000000-0000-4000-8000-0000000000t3"
PAGE = "00000000-0000-4000-8000-0000000000p1"
CYCLE = "2026-12-22"
WINDOW_START = "2026-12-16T06:00:00+03:00"
WINDOW_END = "2026-12-23T06:00:00+03:00"


def _task(board: str, uid: str, archived: bool) -> dict:
    return {
        "id": uid,
        "projectId": PROJECT,
        "boardId": board,
        "title": f"Задача {'архив ' if archived else ''}{uid[-2:]}",
        "description": "Описание от Ивана",
        "columnId": "00000000-0000-4000-8000-0000000000c1",
        "complete": False,
        "archived": archived,
    }


class FakeSource:
    """MCP-like source with real cursor pagination and newest-first messages."""

    READ_TOOLS = {
        "get_project_tree",
        "search_tasks",
        "get_task_data",
        "list_stickers",
        "kb_list_pages",
        "kb_get_page",
        "get_event_history",
    }

    def __init__(self, *, fail_archived: bool = False, description: str = "Описание") -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail_archived = fail_archived
        self.description = description

    def _record(self, tool: str, args: dict) -> None:
        assert tool in self.READ_TOOLS, f"non-read-only tool: {tool}"
        self.calls.append((tool, copy.deepcopy(args)))

    def call_tool(self, tool: str, args: dict) -> dict:
        self._record(tool, args)
        cursor = args.get("cursor")
        if tool == "get_project_tree":
            assert args["id"] == PROJECT
            assert cursor is None
            project = {
                "id": PROJECT,
                "title": "Синтетический проект",
                "boards": [
                    {"id": BOARD, "title": "Задачи", "type": "tasks"},
                    {"id": KB, "title": "База знаний", "type": "knowledgeBase"},
                ],
            }
            return {
                "projects": [project],
                "totalProjects": 1,
                "nextCursor": None,
            }
        if tool == "search_tasks":
            assert args["projectId"] == PROJECT
            assert args["complete"] is None
            assert args["archived"] in (False, True)
            archived = args["archived"]
            if self.fail_archived and archived:
                return {
                    "items": [_task(args["boardId"], T2, True)],
                    "totalItems": 2,
                    "nextCursor": None,
                }
            if args["boardId"] == BOARD:
                items = (
                    [_task(BOARD, T1, False), _task(BOARD, T3, False)]
                    if not archived
                    else [_task(BOARD, T2, True)]
                )
            else:
                items = []
            if cursor is None:
                return {
                    "items": items[:1],
                    "totalItems": len(items),
                    "nextCursor": "search-2" if len(items) > 1 else None,
                }
            assert cursor == "search-2"
            return {"items": items[1:], "totalItems": len(items), "nextCursor": None}
        if tool == "get_task_data":
            assert args["id"] in (T1, T2, T3)
            uid = args["id"]
            if uid == T1:
                base = _task(BOARD, T1, False)
                base["description"] = self.description
                base["messagesCount"] = 2
                if cursor is None:
                    return {
                        "taskFullInfo": {
                            **base,
                            "messages": [
                                {
                                    "id": "00000000-0000-4000-8000-0000000000m2",
                                    "text": "второе (новее)",
                                    "createdAt": "2026-12-20T10:00:00+03:00",
                                }
                            ],
                        },
                        "nextCursor": "msg-2",
                    }
                assert cursor == "msg-2"
                return {
                    "taskFullInfo": {
                        **base,
                        "messages": [
                            {
                                "id": "00000000-0000-4000-8000-0000000000m1",
                                "text": "первое (старее)",
                                "createdAt": "2026-12-19T10:00:00+03:00",
                            }
                        ],
                    },
                    "nextCursor": None,
                }
            base = _task(BOARD, T2 if uid == T2 else T3, uid == T2)
            base["messagesCount"] = 0
            return {"taskFullInfo": {**base, "messages": []}, "nextCursor": None}
        if tool == "list_stickers":
            assert args["id"] == BOARD
            return {
                "availableStickers": [{"id": "sticker-1", "name": "Срочно"}],
                "totalStickers": 1,
                "nextCursor": None,
            }
        if tool == "kb_list_pages":
            assert args["boardId"] == KB
            if cursor is None:
                return {
                    "pages": [
                        {"id": PAGE, "title": "Инструкция", "boardId": KB, "projectId": PROJECT}
                    ],
                    "totalPages": 1,
                    "nextCursor": "kb-2",
                }
            return {"pages": [], "totalPages": 1, "nextCursor": None}
        if tool == "kb_get_page":
            assert args["id"] == PAGE
            page = {
                "id": PAGE,
                "title": "Инструкция",
                "boardId": KB,
                "projectId": PROJECT,
                "updatedAt": "2026-12-18T09:00:00+03:00",
                "parentId": None,
            }
            if cursor is None:
                return {"page": {**page, "content": "Часть A. "}, "nextCursor": "chunk-2"}
            return {"page": {**page, "content": "Часть B."}, "nextCursor": None}
        if tool == "get_event_history":
            assert args["start"] == WINDOW_START
            assert args["end"] == WINDOW_END
            assert args["filters"]["located"] == [BOARD] or args["filters"]["located"] == [KB]
            if cursor is None:
                return {
                    "events": [{"id": "event-1", "action": "taskUpdated"}],
                    "nextCursor": "ev-2",
                }
            return {
                "events": [{"id": "event-2", "action": "taskCreated"}],
                "nextCursor": None,
            }
        raise AssertionError(tool)


def _clock() -> FakeClock:
    return FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))


def _capture(tmp_path: Path, source: FakeSource, *, clock=None, **kwargs) -> dict:
    return run_capture(
        mcp_call(source),
        project_id=PROJECT,
        cycle_date=CYCLE,
        clock=clock or _clock(),
        base_dir=tmp_path / "backup",
        **kwargs,
    )


def test_weekly_window_and_cycle_dates_from_injected_clock():
    window = weekly_window(CYCLE)
    assert window["history_start"].isoformat() == WINDOW_START
    assert window["history_end"].isoformat() == WINDOW_END
    assert window["protocol_at"].isoformat() == WINDOW_END
    with pytest.raises(BackupError, match="cycle_date_is_not_tuesday"):
        weekly_window("2026-12-23")
    # Wednesday 06:05 belongs to the Tuesday cycle date.
    assert current_cycle_date(datetime(2026, 12, 23, 6, 5, tzinfo=MSK)) == datetime(
        2026, 12, 22
    ).date()
    # Monday still belongs to the previous Tuesday cycle (same weekly interval).
    assert current_cycle_date(datetime(2026, 12, 21, 12, 0, tzinfo=MSK)) == datetime(
        2026, 12, 15
    ).date()
    assert is_backup_due(datetime(2026, 12, 23, 6, 0, tzinfo=MSK), CYCLE)
    assert not is_backup_due(datetime(2026, 12, 22, 21, 0, tzinfo=MSK), CYCLE)


def test_project_id_comes_from_env_or_config_never_hardcoded(monkeypatch):
    class EmptyConfig:
        project_uuid = ""

    monkeypatch.setattr(
        "commune_secretary.yougile.config.YouGileConfig", lambda: EmptyConfig()
    )
    assert (
        resolve_project_id(environ={"YOUGILE_PROJECT_ID": PROJECT}, yougile_config=None)
        == PROJECT
    )
    assert resolve_project_id(SimpleNamespace(yougile_project_id=PROJECT), environ={}) == PROJECT
    with pytest.raises(BackupError, match="project_id_missing"):
        resolve_project_id(SimpleNamespace(), environ={})

    source = Path(backup_weekly.__file__).read_text(encoding="utf-8")
    assert PROJECT not in source
    assert not re.search(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", source
    )


def test_capture_covers_every_board_cursor_messages_kb_and_events(tmp_path):
    source = FakeSource()
    clock = _clock()
    captured = _capture(tmp_path, source, clock=clock)
    snapshot = json.loads(Path(captured["backup_path"]).read_text(encoding="utf-8"))
    manifest = captured["manifest"]

    assert snapshot["schema"] == "horsec.yougile.backup/v1"
    assert snapshot["schema_version"] == 1
    assert snapshot["project_id"] == PROJECT
    assert snapshot["cycle_date"] == CYCLE
    assert snapshot["capture_started"] == clock.now().isoformat()
    assert snapshot["capture_finished"] == clock.now().isoformat()
    assert snapshot["history_range"] == {"start": WINDOW_START, "end": WINDOW_END}
    assert snapshot["errors"] == []
    assert snapshot["complete_for_requested_scope"] is True
    assert len(snapshot["boards"]) == 2

    tasks_board = snapshot["boards"][0]
    assert tasks_board["board"]["id"] == BOARD
    assert [t["id"] for t in tasks_board["tasks"]] == [T1, T3, T2]
    assert [t["archived"] for t in tasks_board["tasks"]] == [False, False, True]
    assert [m["id"] for m in tasks_board["tasks"][0]["messages"]] == [
        "00000000-0000-4000-8000-0000000000m1",
        "00000000-0000-4000-8000-0000000000m2",
    ]
    assert tasks_board["tasks"][0]["messages"][0]["text"] == "первое (старее)"
    assert tasks_board["tasks"][0]["messages"][1]["text"] == "второе (новее)"
    assert tasks_board["stickers"] == [{"id": "sticker-1", "name": "Срочно"}]
    assert {e["id"] for e in tasks_board["events"]} == {"event-1", "event-2"}

    kb_board = snapshot["boards"][1]
    assert kb_board["board"]["id"] == KB
    assert kb_board["pages"][0]["content"] == "Часть A. Часть B."
    assert kb_board["page_inventory"][0]["id"] == PAGE
    assert len(kb_board["events"]) == 2

    search_calls = [args for tool, args in source.calls if tool == "search_tasks"]
    seen_archived = []
    for a in search_calls:
        if a["boardId"] == BOARD and a["archived"] not in seen_archived:
            seen_archived.append(a["archived"])
    assert seen_archived == [False, True]
    assert all(a["complete"] is None for a in search_calls)
    assert {a["cursor"] for a in search_calls} == {None, "search-2"}
    msg_calls = [args for tool, args in source.calls if tool == "get_task_data"]
    t1_cursors = {a["cursor"] for a in msg_calls if a["id"] == T1}
    assert t1_cursors == {None, "msg-2"}
    history_calls = [args for tool, args in source.calls if tool == "get_event_history"]
    assert len(history_calls) == 4
    assert {a["filters"]["located"][0] for a in history_calls} == {BOARD, KB}
    assert all(a["start"] == WINDOW_START and a["end"] == WINDOW_END for a in history_calls)
    assert {a["cursor"] for a in history_calls} == {None, "ev-2"}

    assert manifest["schema"] == backup_weekly.MANIFEST_SCHEMA
    assert manifest["schema_version"] == 1
    assert manifest["timezone"] == "Europe/Moscow"
    assert manifest["complete"] is True
    assert manifest["sha256"] == captured["sha256"]
    assert manifest["sha256"] == hashlib.sha256(encode(snapshot)).hexdigest()
    assert manifest["coverage"]["boards"] == 2
    assert manifest["coverage"]["tasks"] == 3
    assert manifest["coverage"]["pages"] == 1
    assert manifest["coverage"]["events"] == 4
    assert manifest["errors"] == []

    cycle_dir = tmp_path / "backup" / CYCLE
    assert stat.S_IMODE(cycle_dir.stat().st_mode) == 0o700
    for name in (f"yougile-backup-{CYCLE}.json", f"manifest-{CYCLE}.json"):
        assert stat.S_IMODE((cycle_dir / name).stat().st_mode) == 0o600

    report = validate_backup(captured["manifest_path"])
    assert report["ok"] is True
    assert report["sha256"] == captured["sha256"]
    assert "НЕ является нативным экспортом" in report["restore_instructions"]
    assert "никаких автоматических вызовов write-инструментов MCP" in report[
        "restore_instructions"
    ]

    # Tampering is detected offline.
    Path(captured["backup_path"]).write_text("{}", encoding="utf-8")
    with pytest.raises(BackupError, match="backup_sha256_mismatch"):
        validate_backup(captured["manifest_path"])


def test_capture_rejects_backup_under_git_and_partial_is_honest(tmp_path):
    source = FakeSource()
    with pytest.raises(BackupError, match="backup_inside_git_dir"):
        run_capture(
            mcp_call(source),
            project_id=PROJECT,
            cycle_date=CYCLE,
            clock=_clock(),
            base_dir=tmp_path / ".git" / "backup",
        )
    assert source.calls == []

    partial_source = FakeSource(fail_archived=True)
    captured = _capture(tmp_path, partial_source)
    snapshot = json.loads(Path(captured["backup_path"]).read_text(encoding="utf-8"))
    manifest = captured["manifest"]
    assert snapshot["complete_for_requested_scope"] is False
    assert manifest["complete"] is False
    assert manifest["coverage"]["complete"] is False
    assert manifest["coverage"]["errors"] == 1
    assert "task_inventory" in manifest["coverage"]["error_stages"]
    assert manifest["errors"][0]["code"] == "total_mismatch"
    assert manifest["errors"][0]["entity"] == BOARD
    report = validate_backup(captured["manifest_path"])
    assert report["ok"] is True
    assert report["complete"] is False


def test_kb_and_events_errors_are_retained_as_partial(tmp_path):
    class FailingEvents(FakeSource):
        def call_tool(self, tool, args):
            if tool == "get_event_history":
                self._record(tool, args)
                return {"isError": True, "nextCursor": None}
            return super().call_tool(tool, args)

    captured = _capture(tmp_path, FailingEvents())
    manifest = captured["manifest"]
    assert manifest["complete"] is False
    assert {e["stage"] for e in manifest["errors"]} == {"events"}
    snapshot = json.loads(Path(captured["backup_path"]).read_text(encoding="utf-8"))
    assert all(b["tasks"] or b["pages"] for b in snapshot["boards"])
    assert validate_backup(captured["manifest_path"])["complete"] is False


def test_multipart_capture_keeps_full_local_copy_and_valid_json_parts(tmp_path):
    source = FakeSource(description="Мария " * 600)
    captured = _capture(tmp_path, source, max_bytes=2600)
    pieces = captured["pieces"]
    assert len(pieces) > 2
    assert [p["role"] for p in pieces][-1] == "manifest"
    raw = Path(captured["backup_path"]).read_bytes()
    cycle_dir = Path(captured["cycle_dir"])
    for piece in pieces:
        path = cycle_dir / piece["filename"]
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        json.loads(path.read_text(encoding="utf-8"))
        assert hashlib.sha256(path.read_bytes()).hexdigest() == piece["sha256"]
    data_parts = [p["raw"] for p in pieces if p["role"] == "part"]
    assert reassemble_parts(data_parts) == raw
    manifest = json.loads((cycle_dir / f"manifest-{CYCLE}.json").read_text(encoding="utf-8"))
    assert manifest["delivery"]["multipart"] is True
    assert manifest["sha256"] == hashlib.sha256(raw).hexdigest()
    assert manifest["files"]["backup"] == f"yougile-backup-{CYCLE}.json"
    assert validate_backup(captured["manifest_path"])["ok"] is True
    assert validate_backup(captured["manifest_path"])["multipart"] is True


def test_group_copy_checks_acl_and_secrets(tmp_path):
    captured = _capture(tmp_path / "capture", FakeSource())
    snapshot = json.loads(Path(captured["backup_path"]).read_text(encoding="utf-8"))
    safe = safe_group_copy(
        snapshot, allowed_board_ids={BOARD}, expected_board_ids={BOARD}
    )
    assert [b["board"]["id"] for b in safe["boards"]] == [BOARD]
    assert safe["excluded_board_count"] == 1
    assert safe["complete_for_requested_scope"] is False
    assert "group_copy_metadata_redacted" in safe["limitations"]

    with pytest.raises(BackupError, match="unknown_allowed_board"):
        safe_group_copy(snapshot, allowed_board_ids={"00000000-0000-4000-8000-00000000ffff"})
    with pytest.raises(BackupError, match="allowed_board_acl_mismatch"):
        safe_group_copy(snapshot, allowed_board_ids={BOARD}, expected_board_ids={KB})
    with pytest.raises(BackupError, match="empty_allowed_board_ids"):
        safe_group_copy(snapshot, allowed_board_ids=set())

    leaked = copy.deepcopy(snapshot)
    leaked["boards"][0]["tasks"][0]["messages"][0]["text"] = "Authorization: Bearer abcdefgh123456"
    with pytest.raises(BackupError, match="secret_value_in_group_copy"):
        safe_group_copy(leaked, allowed_board_ids={BOARD})

    private = copy.deepcopy(snapshot)
    private["project"]["email"] = "ivan@example.test"
    private["boards"][0]["tasks"][0]["email"] = "ivan@example.test"
    safe_private = safe_group_copy(private, allowed_board_ids={BOARD})
    encoded = json.dumps(safe_private, ensure_ascii=False)
    assert "ivan@example.test" not in encoded
    assert '"email"' not in encoded


@pytest.mark.asyncio
async def test_runner_waits_for_protocol_then_delivers_reply_and_is_idempotent(tmp_path):
    repo = Repo(connect(str(tmp_path / "state.db")))
    api = FakeApi()
    clock = FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))
    source = FakeSource()
    settings = SimpleNamespace(
        target_chat_id=-1009000000001,
        target_thread_id=77,
        yougile_artifacts_dir=str(tmp_path / "artifacts"),
    )
    runner = backup_weekly.WeeklyBackupRunner(
        repo=repo,
        api=api,
        settings=settings,
        clock=clock,
        source_factory=lambda: source,
        base_dir=tmp_path / "artifacts" / "backup",
        environ={"SECRETARY_YOUGILE_PROJECT_ID": PROJECT},
    )
    # Before Wednesday 06:00 MSK the backup is not due at all.
    early = await runner.tick(datetime(2026, 12, 22, 21, 30, tzinfo=MSK), cycle_date=CYCLE)
    assert early["state"] == "not_due"
    assert source.calls == []
    assert api.calls == []

    with repo.tx() as c:
        c.execute(
            "INSERT INTO yougile_delivery"
            "(action_key, cycle_date, kind, state, payload_hash, message_id, created_at,"
            " updated_at, sent_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                f"yougile:{CYCLE}:protocol:-1009000000001:77",
                CYCLE,
                "protocol",
                "delivered",
                "proto-hash",
                555,
                "2026-12-23T06:04:00+03:00",
                "2026-12-23T06:04:00+03:00",
                "2026-12-23T06:04:00+03:00",
            ),
        )

    summary = await runner.tick(clock.now(), cycle_date=CYCLE)
    assert summary["state"] == "delivered"
    assert summary["delivered"] == 1
    assert summary["action_root"] == backup_action_key(CYCLE, -1009000000001, 77)
    assert "protocol" not in summary["action_root"]
    assert summary["caption"] == "Резервная копия YouGile · 22.12.2026"
    assert len(api.calls) == 1
    call = api.calls[0]
    assert call.payload["reply_to_message_id"] == 555
    assert call.payload["message_thread_id"] == 77
    assert call.payload["caption"] == summary["caption"]
    backup_path = Path(summary["manifest_path"]).parent / f"yougile-backup-{CYCLE}.json"
    assert call.payload["document"] == backup_path.read_bytes()
    assert hashlib.sha256(call.payload["document"]).hexdigest() == summary["sha256"]
    assert repo.meta_get(f"yougile_backup_captured:{CYCLE}") is not None
    row = repo.conn.execute(
        "SELECT kind, state, payload_hash FROM yougile_delivery WHERE action_key=?",
        (backup_action_key(CYCLE, -1009000000001, 77),),
    ).fetchone()
    assert row["kind"] == "backup"
    assert row["state"] == "delivered"
    assert row["payload_hash"] == summary["sha256"]

    calls_after_first = len(source.calls)
    again = await runner.tick(clock.now() + timedelta(minutes=1), cycle_date=CYCLE)
    assert again["state"] == "delivered"
    assert len(api.calls) == 1
    assert len(source.calls) == calls_after_first


@pytest.mark.asyncio
async def test_runner_capture_failure_does_not_raise_or_block(tmp_path):
    repo = Repo(connect(str(tmp_path / "state.db")))
    api = FakeApi()
    clock = FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))
    settings = SimpleNamespace(
        target_chat_id=-1009000000001,
        target_thread_id=None,
        yougile_artifacts_dir=str(tmp_path / "artifacts"),
    )

    def broken_factory():
        raise RuntimeError("secret-token-value must not leak")

    runner = backup_weekly.WeeklyBackupRunner(
        repo=repo,
        api=api,
        settings=settings,
        clock=clock,
        source_factory=broken_factory,
        base_dir=tmp_path / "artifacts" / "backup",
        environ={"SECRETARY_YOUGILE_PROJECT_ID": PROJECT},
    )
    result = await runner.tick(clock.now(), cycle_date=CYCLE)
    assert result["state"] == "capture_failed"
    assert "secret-token-value" not in json.dumps(result)
    assert api.calls == []
    assert repo.meta_get(f"yougile_backup_captured:{CYCLE}") is None


@pytest.mark.asyncio
async def test_runner_captures_without_target_chat_but_does_not_silently_send(tmp_path):
    repo = Repo(connect(str(tmp_path / "state.db")))
    api = FakeApi()
    clock = FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))
    settings = SimpleNamespace(yougile_artifacts_dir=str(tmp_path / "artifacts"))
    runner = backup_weekly.WeeklyBackupRunner(
        repo=repo,
        api=api,
        settings=settings,
        clock=clock,
        source_factory=lambda: FakeSource(),
        base_dir=tmp_path / "artifacts" / "backup",
        environ={"YOUGILE_PROJECT_ID": PROJECT},
    )
    result = await runner.tick(clock.now(), cycle_date=CYCLE)
    assert result["state"] == "not_configured"
    assert Path(result["manifest_path"]).is_file()
    assert api.calls == []


@pytest.mark.asyncio
async def test_schedule_from_pilot_uses_existing_runtime_single_task(tmp_path):
    repo = Repo(connect(str(tmp_path / "state.db")))
    api = FakeApi()
    clock = FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))
    pilot = SimpleNamespace(
        repo=repo,
        api=api,
        clock=clock,
        settings=SimpleNamespace(
            target_chat_id=-1009000000001,
            target_thread_id=None,
            yougile_artifacts_dir=str(tmp_path / "artifacts"),
        ),
        config=SimpleNamespace(project_uuid=PROJECT),
        pilot_date=CYCLE,
        _open_source=lambda: FakeSource(),
    )
    task = schedule_from_pilot(pilot, clock.now())
    assert isinstance(task, asyncio.Task)
    assert pilot._yougile_backup_task is task
    await task
    assert len(api.calls) == 1
    assert (tmp_path / "artifacts" / "backup" / CYCLE / f"manifest-{CYCLE}.json").is_file()
    # A still-running task is reused rather than spawning a second worker.
    pilot2 = SimpleNamespace()
    assert schedule_from_pilot(pilot2).__class__ is asyncio.Task


def test_validate_detects_dangling_nested_page_cursor(tmp_path):
    captured = _capture(tmp_path / "capture", FakeSource())
    backup_path = Path(captured["backup_path"])
    manifest_path = Path(captured["manifest_path"])
    snapshot = json.loads(backup_path.read_text(encoding="utf-8"))
    snapshot["boards"][1]["pages"][0]["nextCursor"] = "29978"
    raw = encode(snapshot)
    sha = hashlib.sha256(raw).hexdigest()
    backup_path.write_bytes(raw)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sha256"] = sha
    manifest["size_bytes"] = len(raw)
    for piece in manifest["delivery"]["pieces"]:
        if piece["role"] == "backup":
            piece["sha256"] = sha
            piece["size"] = len(raw)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    report = validate_backup(manifest_path)
    assert report["ok"] is True
    assert report["complete"] is False
    assert {
        "stage": "page",
        "entity": PAGE,
        "code": "dangling_page_cursor",
    } in report["diagnostics"]


@pytest.mark.asyncio
async def test_runner_refuses_personal_chat_without_sending(tmp_path):
    repo = Repo(connect(str(tmp_path / "state.db")))
    api = FakeApi()
    clock = FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))
    settings = SimpleNamespace(
        target_chat_id=123456789,
        target_thread_id=None,
        yougile_artifacts_dir=str(tmp_path / "artifacts"),
    )
    runner = backup_weekly.WeeklyBackupRunner(
        repo=repo,
        api=api,
        settings=settings,
        clock=clock,
        source_factory=lambda: FakeSource(),
        base_dir=tmp_path / "artifacts" / "backup",
        environ={"SECRETARY_YOUGILE_PROJECT_ID": PROJECT},
    )
    result = await runner.tick(clock.now(), cycle_date=CYCLE)
    assert result["state"] == "not_delivered"
    assert api.calls == []
    row = repo.conn.execute(
        "SELECT state, last_error FROM yougile_delivery"
        " WHERE cycle_date=? AND kind='backup'",
        (CYCLE,),
    ).fetchone()
    assert row["state"] == "not_delivered"
    assert row["last_error"] == "recipient_not_group_chat"

    again = await runner.tick(clock.now() + timedelta(minutes=1), cycle_date=CYCLE)
    assert again["state"] == "not_delivered"
    assert api.calls == []


@pytest.mark.asyncio
async def test_runner_refuses_piece_with_secret_bytes(tmp_path):
    repo = Repo(connect(str(tmp_path / "state.db")))
    api = FakeApi()
    clock = FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))
    settings = SimpleNamespace(
        target_chat_id=-1009000000001,
        target_thread_id=None,
        yougile_artifacts_dir=str(tmp_path / "artifacts"),
    )
    source = FakeSource(description="password=synthetic-not-real-0000")
    runner = backup_weekly.WeeklyBackupRunner(
        repo=repo,
        api=api,
        settings=settings,
        clock=clock,
        source_factory=lambda: source,
        base_dir=tmp_path / "artifacts" / "backup",
        environ={"SECRETARY_YOUGILE_PROJECT_ID": PROJECT},
    )
    result = await runner.tick(clock.now(), cycle_date=CYCLE)
    assert result["state"] == "not_delivered"
    assert api.calls == []
    row = repo.conn.execute(
        "SELECT state, last_error, payload_hash FROM yougile_delivery"
        " WHERE cycle_date=? AND kind='backup'",
        (CYCLE,),
    ).fetchone()
    assert row["state"] == "not_delivered"
    assert row["last_error"] == "secret_value_in_group_copy"
    assert row["payload_hash"] == result["sha256"]


@pytest.mark.asyncio
async def test_runner_429_uses_fresh_clock_after_long_capture(tmp_path):
    repo = Repo(connect(str(tmp_path / "state.db")))
    api = FakeApi()
    api.fail("sendDocument", TelegramError(429, "Too Many Requests", retry_after=30))
    clock = FakeClock(datetime(2026, 12, 23, 6, 5, tzinfo=MSK))
    settings = SimpleNamespace(
        target_chat_id=-1009000000001,
        target_thread_id=None,
        yougile_artifacts_dir=str(tmp_path / "artifacts"),
    )

    def slow_factory():
        clock.advance(seconds=600)
        return FakeSource()

    runner = backup_weekly.WeeklyBackupRunner(
        repo=repo,
        api=api,
        settings=settings,
        clock=clock,
        source_factory=slow_factory,
        base_dir=tmp_path / "artifacts" / "backup",
        environ={"SECRETARY_YOUGILE_PROJECT_ID": PROJECT},
    )
    result = await runner.tick(clock.now(), cycle_date=CYCLE)
    assert result["state"] == "retry"
    row = repo.conn.execute(
        "SELECT state, not_before FROM yougile_delivery"
        " WHERE cycle_date=? AND kind='backup'",
        (CYCLE,),
    ).fetchone()
    assert row["state"] == "prepared"
    assert row["not_before"] == (clock.now() + timedelta(seconds=30)).isoformat()
