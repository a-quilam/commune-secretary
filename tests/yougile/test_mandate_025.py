"""Тесты мандата 0.2.5 слоя YouGile на синтетических MCP-ответах.

Все значения синтетические (uuid-подобные ID, имена «Иван»/«Мария»);
сеть и реальные данные коммуны не используются.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile.models import EventType
from commune_secretary.yougile.source import RetryPolicy, normalize_event
from commune_secretary.yougile.timeparse import parse_meeting_datetime

TASK_A = "11111111-1111-4111-8111-111111111111"
TASK_B = "22222222-2222-4222-8222-222222222222"
BOARD_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
BOARD_OTHER = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
PROJECT_A = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PROJECT_OTHER = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
PAGE_A = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
MSK = timezone(timedelta(hours=3))


class ScriptedTransport:
    """In-process MCP-транспорт: обработчики tools/call возвращают тело."""

    def __init__(self, handlers):
        self.handlers = handlers
        self.calls: list[tuple[str, dict]] = []

    def post(self, url, payload, headers, timeout):
        method = payload.get("method")
        if method == "initialize":
            return (
                200,
                {"result": {"protocolVersion": "2025-06-18", "serverInfo": {"name": "synthetic"}}},
                {"mcp-session-id": "s1"},
                "",
            )
        if method == "notifications/initialized":
            return 200, {"result": {}}, {}, ""
        if method == "tools/list":
            names = [
                "get_project_tree",
                "kb_list_pages",
                "kb_get_page",
                "get_event_history",
                "get_task_history",
                "get_task_data",
                "search_tasks",
                "list_stickers",
            ]
            return 200, {"result": {"tools": [{"name": n} for n in names]}}, {}, ""
        if method == "tools/call":
            name = payload["params"]["name"]
            args = payload["params"].get("arguments") or {}
            self.calls.append((name, args))
            handler = self.handlers.get(name)
            if handler is None:
                body = {}
            elif callable(handler):
                body = handler(args)
            else:
                body = handler
            if isinstance(body, Exception):
                raise body
            if isinstance(body, dict) and body.get("__is_error__"):
                return (
                    200,
                    {
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": str(body["__is_error__"])}],
                        }
                    },
                    {},
                    "",
                )
            return (
                200,
                {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                {},
                "",
            )
        return 200, {"error": {"code": -32601, "message": "no such method"}}, {}, ""


def _src(transport):
    return MCPSource(
        lambda: "tok",
        transport=transport,
        retry=RetryPolicy(max_attempts=1, sleep=lambda s: None),
    )


def _card(task=TASK_A, *, board=BOARD_A, project=PROJECT_A, description="Описание Ивана"):
    return {
        "id": task,
        "taskId": "RNDM-101",
        "title": "Задача Марии",
        "description": description,
        "boardId": board,
        "projectId": project,
        "columnId": "col-1",
        "complete": False,
        "assignedUserIds": ["user-ivan"],
    }


def _event(kind, *, task=TASK_A, changed=None, extra_inner=None, suffix=""):
    inner = {"obj": task, "type": kind}
    if extra_inner:
        inner.update(extra_inner)
    return {
        "event_id": f"ev-{kind}{suffix}",
        "id": f"ev-{kind}{suffix}",
        "timestamp": "2026-12-15T10:00:00+03:00",
        "changeType": kind,
        "changedObjectId": changed if changed is not None else task,
        "objectId": task,
        "taskId": "RNDM-101",
        "task": {"id": task, "taskId": "RNDM-101"},
        "content": {"rawEvent": inner},
    }


def test_parse_meeting_datetime_naive_is_moscow_not_utc():
    dt, code = parse_meeting_datetime("2026-12-15T10:00:00")
    assert code is None
    assert dt is not None and dt.tzinfo is not None
    assert dt.utcoffset() == timedelta(hours=3)
    assert dt.hour == 10
    assert dt != datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


def test_parse_meeting_datetime_aware_keeps_instant_and_rejects_garbage():
    dt, _ = parse_meeting_datetime("2026-12-15T10:00:00+05:00")
    assert dt is not None and dt.tzinfo is not None
    assert dt == datetime(2026, 12, 15, 5, 0, tzinfo=UTC)
    bad, code = parse_meeting_datetime("не-дата")
    assert bad is None and code is not None


def test_list_and_get_meeting_page_use_same_timezone_parser():
    page_raw = {
        "id": PAGE_A,
        "title": "Собрание 15.12.2026",
        "content": "Ведущий: Иван\nСекретарь: Мария",
        "createdAt": "2026-12-15T10:00:00",
        "updatedAt": "2026-12-15T11:00:00+03:00",
    }
    t = ScriptedTransport(
        {
            "kb_list_pages": {"pages": [page_raw]},
            "kb_get_page": {"page": page_raw, "nextCursor": None},
        }
    )
    s = _src(t)
    s.initialize()
    listed = s.list_meeting_pages()
    detail = s.get_meeting_page(PAGE_A)
    assert listed.items[0].created_at == detail.created_at
    assert listed.items[0].updated_at == detail.updated_at
    assert detail.created_at is not None
    assert detail.created_at.utcoffset() == timedelta(hours=3)
    assert detail.created_at.hour == 10
    assert detail.updated_at is not None
    assert detail.updated_at == datetime(2026, 12, 15, 8, 0, tzinfo=UTC)


def test_get_meeting_page_joins_chunks_until_null_next_cursor():
    calls = []

    def handler(args):
        calls.append(args)
        if args["cursor"] is None:
            return {
                "page": {
                    "id": PAGE_A,
                    "title": "Собрание",
                    "createdAt": "2026-12-15T10:00:00",
                    "updatedAt": "2026-12-15T11:00:00+03:00",
                    "content": "Часть 1. ",
                },
                "nextCursor": "chunk-2",
            }
        if args["cursor"] == "chunk-2":
            return {
                "page": {"id": PAGE_A, "title": "Собрание", "content": "Часть 2."},
                "nextCursor": None,
            }
        raise AssertionError("unexpected cursor")

    s = _src(ScriptedTransport({"kb_get_page": handler}))
    s.initialize()
    page = s.get_meeting_page(PAGE_A)
    assert page.content_markdown == "Часть 1. Часть 2."
    assert [c["cursor"] for c in calls] == [None, "chunk-2"]
    assert page.created_at is not None and page.created_at.utcoffset() == timedelta(hours=3)


def test_get_meeting_page_repeated_cursor_raises_pagination_error():
    def handler(args):
        return {
            "page": {"id": PAGE_A, "title": "Собрание", "content": "фрагмент"},
            "nextCursor": "same",
        }

    s = _src(ScriptedTransport({"kb_get_page": handler}))
    s.initialize()
    with pytest.raises(Exception) as exc:
        s.get_meeting_page(PAGE_A)
    assert "pagination" in str(exc.value).lower()


def test_message_event_links_card_uuid_not_composite_message_id():
    composite = f"{TASK_A}:1734256800000"
    raw = _event("message", changed=composite)
    ev = normalize_event(raw, "mcp")
    assert ev.event_type == EventType.TASK_COMMENT_ADDED
    assert ev.task_uuid == TASK_A
    assert ev.task_uuid != composite
    assert ev.message_id == composite
    assert ev.message_timestamp_ms == 1734256800000
    assert ev.task_public_id == "RNDM-101"


def test_message_event_different_object_ids_not_attached_as_phantom():
    raw = _event("message", changed=f"{TASK_A}:1734256800000")
    raw["objectId"] = TASK_B
    raw["content"]["rawEvent"]["obj"] = TASK_B
    ev = normalize_event(raw, "mcp")
    assert ev.task_uuid == TASK_B
    assert ev.message_id == f"{TASK_A}:1734256800000"


def test_restore_after_delete_and_complete_vs_done_and_uncomplete():
    events = [
        _event("delete", suffix="-1"),
        _event("restore", suffix="-2"),
        _event("done", suffix="-3"),
        _event("complete", suffix="-4"),
        _event("uncomplete", suffix="-5"),
    ]

    def history_handler(args):
        assert args["id"] == TASK_A
        return {"events": events, "nextCursor": None}

    s = _src(ScriptedTransport({"get_task_history": history_handler}))
    s.initialize()
    res = s.get_task_history(TASK_A, since=datetime(2026, 12, 1, tzinfo=MSK), until=datetime(2026, 12, 16, tzinfo=MSK))
    types = [e.event_type for e in res.items]
    assert types == [
        EventType.TASK_DELETED,
        EventType.TASK_RESTORED,
        EventType.TASK_COMPLETED,
        EventType.TASK_ARCHIVED,
        EventType.TASK_RESTORED,
    ]
    assert all(e.task_uuid == TASK_A for e in res.items)
    assert len(res.raw_items) == len(events)


def test_sticker_text_and_string_do_not_change_assignee():
    for kind in ("text", "string"):
        ev = normalize_event(
            _event(kind, extra_inner={"stickerId": "sticker-author", "text": "Иван"}),
            "mcp",
        )
        assert ev.event_type == EventType.TASK_STICKER_CHANGED
        assert ev.event_type != EventType.TASK_ASSIGNEES_CHANGED
        assert ev.sticker_uuid == "sticker-author"
        assert ev.task_uuid == TASK_A


def test_board_events_scope_raw_preserved_and_foreign_board_excluded():
    ev_ok = _event("text", extra_inner={"stickerId": "sticker-1", "text": "Иван"})
    ev_ok["boardId"] = BOARD_A
    ev_fail = _event("restore", task=TASK_B, suffix="-foreign")
    ev_fail["boardId"] = BOARD_OTHER
    ev_fail["projectId"] = PROJECT_OTHER
    seen_args = []

    def handler(args):
        seen_args.append(args)
        return {"events": [ev_ok, ev_fail], "nextCursor": None}

    s = _src(ScriptedTransport({"get_event_history": handler}))
    s.initialize()
    since = datetime(2026, 12, 1, tzinfo=MSK)
    until = datetime(2026, 12, 16, tzinfo=MSK)
    res = s.get_board_events(BOARD_A, since=since, until=until)
    assert seen_args[0]["filters"]["located"] == [BOARD_A]
    assert seen_args[0]["start"] == since.isoformat()
    assert seen_args[0]["end"] == until.isoformat()
    assert len(res.raw_items) == 2
    assert len(res.items) == 1 and res.items[0].task_uuid == TASK_A
    assert res.complete is False
    assert any(isinstance(e, Exception) for e in res.errors)


def test_task_history_scope_rejects_foreign_card_event():
    foreign = _event("restore", task=TASK_B)
    res = _src(ScriptedTransport({"get_task_history": {"events": [foreign], "nextCursor": None}}))
    res.initialize()
    out = res.get_task_history(TASK_A, since=datetime(2026, 12, 1, tzinfo=MSK), until=datetime(2026, 12, 16, tzinfo=MSK))
    assert out.items == []
    assert out.complete is False
    assert len(out.raw_items) == 1


def test_get_task_data_multipage_merge_newest_first_to_chronological():
    page1 = {
        "taskFullInfo": _card(),
        "messages": [
            {"id": "m2", "text": "Мария: второе", "timestamp": "2026-12-15T10:02:00+03:00"},
            {"id": "m3", "text": "Иван: третье", "timestamp": "2026-12-15T10:03:00+03:00"},
        ],
        "nextCursor": "c1",
        "totalMessages": 4,
    }
    page2 = {
        "taskFullInfo": _card(),
        "messages": [
            {"id": "m0", "text": "Иван: нулевое", "timestamp": "2026-12-15T10:00:00+03:00"},
            {"id": "m1", "text": "Мария: первое", "timestamp": "2026-12-15T10:01:00+03:00"},
            # дубль на границе страниц с тем же содержимым — должен схлопнуться
            {"id": "m2", "text": "Мария: второе", "timestamp": "2026-12-15T10:02:00+03:00"},
        ],
        "nextCursor": None,
        "totalMessages": 4,
    }

    def handler(args):
        return page1 if args.get("cursor") is None else page2

    t = ScriptedTransport({"get_task_data": handler})
    s = _src(t)
    s.initialize()
    out = s._fetch_task_data(TASK_A)
    assert out["complete"] is True
    assert [m["id"] for m in out["messages"]] == ["m0", "m1", "m2", "m3"]
    assert out["chat_available"] is True
    assert out["page_count"] == 2


def test_get_task_data_missing_total_is_not_error():
    body = {
        "taskFullInfo": _card(),
        "messages": [{"id": "m1", "text": "Мария: привет"}],
        "nextCursor": None,
    }
    s = _src(ScriptedTransport({"get_task_data": body}))
    s.initialize()
    out = s._fetch_task_data(TASK_A)
    assert out["complete"] is True
    assert out["chat_available"] is True
    assert out["total"] is None


def test_get_task_data_invalid_total_disables_chat_only():
    body = {
        "taskFullInfo": _card(),
        "messages": [{"id": "m1", "text": "Мария: привет"}],
        "nextCursor": None,
        "totalMessages": -7,
    }
    s = _src(ScriptedTransport({"get_task_data": body}))
    s.initialize()
    out = s._fetch_task_data(TASK_A)
    assert out["task_present"] is True
    assert out["chat_available"] is False
    assert "chat_total_invalid" in out["errors"]
    assert out["complete"] is False


def test_get_task_data_repeated_cursor_reports_coverage_error_and_keeps_records():
    pages = {
        None: {
            "taskFullInfo": _card(),
            "messages": [{"id": "m2", "text": "Мария: новее"}],
            "nextCursor": "c1",
            "totalMessages": 2,
        },
        "c1": {
            "taskFullInfo": _card(),
            "messages": [{"id": "m1", "text": "Иван: старее"}],
            "nextCursor": "c1",
            "totalMessages": 2,
        },
    }
    calls = []

    def handler(args):
        calls.append(args.get("cursor"))
        return pages[args.get("cursor")]

    s = _src(ScriptedTransport({"get_task_data": handler}))
    s.initialize()
    out = s._fetch_task_data(TASK_A)
    assert len(calls) == 2  # нет бесконечного цикла
    assert "chat_cursor_repeated" in out["errors"]
    assert out["chat_available"] is False
    assert [m["id"] for m in out["messages"]] == ["m1", "m2"]


def test_get_task_data_conflicting_duplicate_keeps_first_and_flags_error():
    page1 = {
        "taskFullInfo": _card(),
        "messages": [{"id": "m1", "text": "Мария: новее"}],
        "nextCursor": "c1",
        "totalMessages": 1,
    }
    page2 = {
        "taskFullInfo": _card(),
        "messages": [{"id": "m1", "text": "Иван: другое содержимое"}],
        "nextCursor": None,
        "totalMessages": 1,
    }
    s = _src(ScriptedTransport({"get_task_data": lambda a: page1 if a.get("cursor") is None else page2}))
    s.initialize()
    out = s._fetch_task_data(TASK_A)
    assert "message_duplicate_conflict" in out["errors"]
    assert out["chat_available"] is False
    assert len(out["messages"]) == 1
    assert out["messages"][0]["text"] == "Мария: новее"


def test_get_task_data_empty_messages_vs_tool_error():
    empty = {
        "taskFullInfo": _card(),
        "messages": [],
        "nextCursor": None,
        "totalMessages": 0,
    }
    s = _src(ScriptedTransport({"get_task_data": empty}))
    s.initialize()
    ok = s._fetch_task_data(TASK_A)
    assert ok["complete"] is True and ok["chat_available"] is True
    assert ok["messages"] == []

    err = _src(ScriptedTransport({"get_task_data": {"__is_error__": "tool crashed"}}))
    err.initialize()
    bad = err._fetch_task_data(TASK_A)
    assert bad["complete"] is False
    assert bad["task_present"] is False
    assert bad["chat_available"] is False
    assert "card_unavailable" in bad["errors"]


def _read_card_handler(card_map, history_map, card_calls):
    def handler(args):
        cid = args["id"]
        card_calls.append(cid)
        if cid in card_map:
            value = card_map[cid]
            if isinstance(value, Exception):
                raise value
            if isinstance(value, dict) and "__is_error__" in value:
                return value
            return value
        return {"__is_error__": "not found"}

    return handler


def test_read_card_coverage_per_card_and_one_card_error_does_not_block_other():
    good_card = _card(TASK_A)
    good_history = {
        "events": [_event("done", task=TASK_A)],
        "nextCursor": None,
    }
    card_calls, history_calls = [], []

    def card_handler(args):
        card_calls.append(args["id"])
        if args["id"] == TASK_A:
            return {
                "taskFullInfo": good_card,
                "messages": [
                    {"id": "m1", "text": "Мария: привет"},
                    {"id": "m2", "text": "Иван: ответ"},
                ],
                "nextCursor": None,
                "totalMessages": 2,
            }
        return {"__is_error__": "card B unavailable"}

    def history_handler(args):
        history_calls.append(args["id"])
        assert args["id"] == TASK_A  # не делаем запросов по чужому/фантомному id
        return good_history

    s = _src(
        ScriptedTransport(
            {"get_task_data": card_handler, "get_task_history": history_handler}
        )
    )
    s.initialize()
    since = datetime(2026, 12, 1, tzinfo=MSK)
    until = datetime(2026, 12, 16, tzinfo=MSK)
    good = s.read_card(
        TASK_A,
        since=since,
        until=until,
        board_uuid=BOARD_A,
        project_uuid=PROJECT_A,
        header_version_available=True,
    )
    assert good.coverage.card_fetched is True
    assert good.coverage.history_fetched is True
    assert good.coverage.interval_covered is True
    assert good.coverage.description_available is True
    assert good.coverage.chat_available is True
    assert good.coverage.header_version_available is True
    assert good.coverage.errors == []
    assert [m["id"] for m in good.messages] == ["m1", "m2"]
    assert good.task is not None and good.task.uuid == TASK_A
    assert len(good.raw_history_pages) == 1
    assert len(good.raw_events) == 1

    bad = s.read_card(
        TASK_B,
        since=since,
        until=until,
        board_uuid=BOARD_A,
        project_uuid=PROJECT_A,
        header_version_available=False,
    )
    assert bad.coverage.card_fetched is False
    assert bad.coverage.history_fetched is False
    assert bad.coverage.interval_covered is False
    assert bad.coverage.chat_available is False
    assert "card_unavailable" in bad.coverage.errors
    assert history_calls == [TASK_A]
    # хорошая карточка подтверждена независимо от ошибки второй
    assert good.coverage.card_fetched is True


def test_read_card_scope_mismatch_and_description_unavailable():
    other = _card(TASK_A, board=BOARD_OTHER, project=PROJECT_OTHER)
    s = _src(ScriptedTransport({"get_task_data": {"taskFullInfo": other, "messages": [], "nextCursor": None, "totalMessages": 0}}))
    s.initialize()
    cd = s.read_card(
        TASK_A,
        since=datetime(2026, 12, 1, tzinfo=MSK),
        until=datetime(2026, 12, 16, tzinfo=MSK),
        board_uuid=BOARD_A,
        project_uuid=PROJECT_A,
    )
    assert cd.coverage.card_fetched is False
    assert "card_scope_mismatch" in cd.coverage.errors


def test_read_card_id_mismatch_is_not_attached():
    wrong = _card(TASK_B)
    s = _src(ScriptedTransport({"get_task_data": {"taskFullInfo": wrong, "messages": [], "nextCursor": None, "totalMessages": 0}}))
    s.initialize()
    cd = s.read_card(
        TASK_A,
        since=datetime(2026, 12, 1, tzinfo=MSK),
        until=datetime(2026, 12, 16, tzinfo=MSK),
        board_uuid=BOARD_A,
        project_uuid=PROJECT_A,
    )
    assert cd.coverage.card_fetched is False
    assert "card_id_mismatch" in cd.coverage.errors
    assert cd.task is None
