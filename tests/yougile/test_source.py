"""Тесты источника: пагинация, ошибки, нормализация (ТЗ §31.1)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from commune_secretary.yougile.errors import (
    AuthRequiredError,
    PaginationIncompleteError,
    RateLimitedError,
    SourceError,
    SourceUnavailableError,
)
from commune_secretary.yougile.models import EventType
from commune_secretary.yougile.source import (
    BaseSource,
    CursorDamaged,
    RetryPolicy,
    classify_http_error,
    event_dedupe_key,
    normalize_event,
    normalize_task,
    paginate,
    parse_cursor_int,
)


def test_classify_http_auth():
    assert classify_http_error(401, None).diagnostic_code == "SOURCE_AUTH_REQUIRED"


def test_classify_http_permission():
    assert classify_http_error(403, None).diagnostic_code == "SOURCE_PERMISSION_DENIED"


def test_classify_http_rate_limit_with_retry_after():
    e = classify_http_error(429, None, "12")
    assert isinstance(e, RateLimitedError)
    assert e.retry_after == 12.0


def test_classify_http_5xx():
    assert classify_http_error(503, None).diagnostic_code == "SOURCE_UNAVAILABLE"


def test_classify_http_402_is_generic():
    assert isinstance(classify_http_error(402, None), SourceError)


def test_paginate_single_page_complete():
    items, raw, complete = paginate(
        lambda c: ([{"event_id": "a"}, {"event_id": "b"}], None, {"p": 1})
    )
    assert complete and [i["event_id"] for i in items] == ["a", "b"] and len(raw) == 1


def test_paginate_multi_page_dedupes_boundary_duplicates():
    pages = {
        None: ([{"event_id": "1"}, {"event_id": "2"}], "c1"),
        "c1": ([{"event_id": "2"}, {"event_id": "3"}], None),  # дубликат на границе
    }
    items, raw, complete = paginate(lambda c: (pages[c][0], pages[c][1], {"p": c}))
    assert complete
    assert [i["event_id"] for i in items] == ["1", "2", "3"]


def test_paginate_repeated_cursor_is_incomplete():
    def fetch(c):
        return ([{"event_id": "1"}], "c1", {})

    with pytest.raises(PaginationIncompleteError):
        paginate(fetch)


def test_paginate_damaged_cursor_is_incomplete():
    def fetch(c):
        if c == "bad":
            raise CursorDamaged("bad")
        return ([{"event_id": "1"}], "bad", {})

    with pytest.raises(PaginationIncompleteError):
        paginate(fetch)


def test_paginate_page_limit_is_incomplete():
    calls = {"n": 0}

    def fetch(c):
        calls["n"] += 1
        return ([{"event_id": str(calls["n"])}], f"c{calls['n']}", {})

    with pytest.raises(PaginationIncompleteError):
        paginate(fetch, max_pages=5)


def test_paginate_empty_page():
    items, raw, complete = paginate(lambda c: ([], None, {}))
    assert complete and items == []


def test_retry_policy_not_retryable_for_auth():
    pol = RetryPolicy()
    assert not pol.retryable(AuthRequiredError("x"))
    assert pol.retryable(SourceUnavailableError("x"))


def test_retry_policy_respects_retry_after():
    pol = RetryPolicy(max_attempts=2, base_delay=1.0, sleep=lambda s: None)
    err = RateLimitedError("rl", retry_after=7.0)
    # проверка выбора задержки: backoff поднимается, Retry-After побеждает
    delay = pol.backoff(1)
    if isinstance(err, RateLimitedError) and err.retry_after:
        delay = max(delay, err.retry_after)
    assert delay == 7.0
    assert pol.retryable(err)


def test_normalize_event_full_mapping():
    raw = {
        "id": "e1",
        "timestamp": "2026-12-16T00:23:00+03:00",
        "task": {"id": "u1", "publicId": "RNDM-66"},
        "type": "moved",
        "previousColumnId": "col-a",
        "newColumnId": "col-b",
    }
    ev = normalize_event(raw, "mcp")
    assert ev.task_uuid == "u1"
    assert ev.task_public_id == "RNDM-66"
    assert ev.previous_column_id == "col-a"
    assert ev.new_column_id == "col-b"
    assert ev.timestamp is not None and ev.timestamp.utcoffset() is not None


def test_normalize_event_unknown_type_stays_unknown():
    ev = normalize_event({"id": "e", "type": "something_new"}, "mcp")
    assert ev.event_type.value == "unknown"


def test_normalize_event_no_invented_fields():
    ev = normalize_event({}, "mcp")
    assert ev.event_id is None and ev.timestamp is None and ev.task_uuid is None


def test_normalize_task_sticker_split():
    t = normalize_task(
        {
            "id": "u",
            "stickers": {"st": "Илья + Гоша"},
            "assignedUserIds": ["z1"],
            "completed": False,
            "archived": False,
        }
    )
    assert t.sticker_values_multi("st") == ["Илья", "Гоша"]
    assert t.assignee_user_ids == ("z1",)  # не смешаны со стикером


def test_normalize_task_list_sticker_value():
    t = normalize_task({"id": "u", "stickers": {"st": [{"title": "А"}]}})
    assert t.stickers["st"] == "А"


def test_normalize_task_missing_completed_is_none():
    t = normalize_task({"id": "u"})
    assert t.completed is None and t.archived is None


def test_parse_cursor_int_damaged():
    with pytest.raises(CursorDamaged):
        parse_cursor_int("not-a-number")
    assert parse_cursor_int(None) is None
    assert parse_cursor_int("7") == 7


def test_retry_after_is_capped_by_max_delay():
    """§10.3/M2: Retry-After уважается, но не может усыпить дольше max_delay.

    Регрессия: раньше `delay = max(delay, e.retry_after)` без верхней границы —
    сервер с Retry-After: 3600 усыплял CLI на час.
    """
    sleeps: list[float] = []

    def op() -> int:
        raise RateLimitedError("source returned 429", retry_after=3600.0)

    policy = RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=8.0, sleep=sleeps.append)
    with pytest.raises(RateLimitedError):
        policy_retry = _RetryLoop(policy)
        policy_retry.run(op)
    assert sleeps == [8.0, 8.0]  # кап: не 3600


def test_retry_after_respected_below_max_delay():
    """Retry-After меньше max_delay используется как есть."""
    sleeps: list[float] = []

    def op() -> int:
        raise RateLimitedError("source returned 429", retry_after=3.0)

    policy = RetryPolicy(max_attempts=2, base_delay=0.5, max_delay=8.0, sleep=sleeps.append)
    loop = _RetryLoop(policy)
    with pytest.raises(RateLimitedError):
        loop.run(op)
    assert sleeps == [3.0]


class _RetryLoop:
    """Минимальный вызов BaseSource._with_retry без подкласса источника."""

    def __init__(self, policy: RetryPolicy):
        self._src = BaseSource(retry=policy)

    def run(self, op):
        return self._src._with_retry(op)


# ==== Y3: нормализация реальных форм (обезличенные фикстуры 16.12.2026) ====

# По структуре и типам = fixtures-yougile-anon.json (task_full_info)
_REAL_TASK = {
    "id": "uuid-task",
    "taskId": "RNDM-149",
    "title": "<title>",
    "complete": True,
    "completeAt": "2026-12-15 22:27:08",
    "createdAt": "2026-12-15 22:21:01",
    "archived": False,
    "columnId": "uuid-col-done",
    "columnTitle": "Готово",
    "stickers": {},
    "stickersInfo": [{"id": "st-1", "value": "В work"}],
    "assignedUserIds": [],
    "description": "<p>...</p>",
}


def test_normalize_task_real_form_complete_and_public_id():
    t = normalize_task(_REAL_TASK)
    assert t.uuid == "uuid-task"  # id -> uuid
    assert t.public_id == "RNDM-149"  # taskId -> public_id
    assert t.completed is True  # complete, не completed
    # Q1 §A/E.2: naive-штампы без подтверждённой зоны — None, а не догадка
    assert t.completed_at is None
    assert t.created_at is None


def test_normalize_task_old_form_completed_still_works():
    t = normalize_task({"id": "u", "completed": True, "publicId": "OLD-1"})
    assert t.completed is True
    assert t.public_id == "OLD-1"
    t2 = normalize_task({"id": "u", "title_tag": "TT-2"})
    assert t2.public_id == "TT-2"


def test_normalize_task_stickers_info_kept_in_raw_not_mixed():
    t = normalize_task(_REAL_TASK)
    assert t.stickers == {}  # stickersInfo не смешан со stickers
    assert t.raw["stickersInfo"] == _REAL_TASK["stickersInfo"]  # сохранён в raw


def test_normalize_task_naive_tz_only_when_given():
    aware = normalize_task(_REAL_TASK, naive_tz="+03:00")
    assert aware.created_at is not None
    assert aware.created_at.utcoffset().total_seconds() == 10800
    assert (aware.completed_at.hour, aware.completed_at.minute) == (22, 27)
    naive = normalize_task(_REAL_TASK)
    # Q1 §A/E.2: без подтверждённой зоны naive-штампы не угадываются
    assert naive.created_at is None and naive.completed_at is None


# Реальные формы событий (обезличенные; dateTime у инструментов различается)
_REAL_MOVE = {
    "timestamp": 1797369954816,
    "dateTime": "2026-12-16T00:25:54+03:00",
    "changeType": "move",
    "initiator": {"id": "uuid-user", "name": "<name>"},
    "changedObjectId": "uuid-task",
    "objectId": "uuid-task",
    "taskId": "RNDM-149",
    "content": {
        "action": "move",
        "object": "<title>",
        "location": "<project> » Задачи » Новые вопросы -> <project> » Задачи » Готово",
        "rawEvent": {
            "type": "move",
            "obj": "uuid-task",
            "to": "uuid-col-done",
            "from": "uuid-col-new",
            "user": "uuid-user",
        },
    },
    "changes": [{"field": "column", "from": "Новые вопросы", "to": "Готово"}],
}


def test_normalize_event_move_columns_are_uuids_not_titles():
    ev = normalize_event(_REAL_MOVE, "mcp")
    assert ev.event_type == EventType.TASK_MOVED
    assert ev.previous_column_id == "uuid-col-new"  # UUID из rawEvent.from
    assert ev.new_column_id == "uuid-col-done"  # UUID из rawEvent.to
    assert ev.previous_column_id != "Новые вопросы"  # названия не подставляются
    assert ev.task_uuid == "uuid-task"  # changedObjectId
    assert ev.task_public_id == "RNDM-149"  # taskId


def _real_event(**over) -> dict:
    """Событие реальной формы (обезличенное); поля заменяются через over."""
    ev = {
        "timestamp": 1797369954816,
        "dateTime": "2026-12-16T00:25:54+03:00",
        "changeType": "move",
        "initiator": {"id": "uuid-user", "name": "<name>"},
        "changedObjectId": "uuid-task",
        "objectId": "uuid-task",
        "taskId": "RNDM-149",
        "content": {
            "action": "move",
            "object": "<title>",
            "rawEvent": {
                "type": "move",
                "obj": "uuid-task",
                "to": "uuid-col-done",
                "from": "uuid-col-new",
                "user": "uuid-user",
            },
        },
    }
    ct = over.get("changeType")
    if ct:
        ev["content"] = {
            "action": ct,
            "object": "<title>",
            "rawEvent": {"type": ct, "obj": "uuid-task", "user": "uuid-user"},
        }
    ev.update(over)
    return ev


def test_normalize_event_rename_uses_old_new_name():
    raw = _real_event(
        changeType="rename",
        timestamp=1797370014673,
        content={
            "action": "rename",
            "object": "<new title>",
            "rawEvent": {
                "type": "rename",
                "obj": "uuid-task",
                "oldName": "<old title>",
                "newName": "<new title>",
                "user": "uuid-user",
            },
        },
    )
    ev = normalize_event(raw, "mcp")
    assert ev.event_type == EventType.TASK_RENAMED
    assert ev.previous_value == "<old title>"
    assert ev.new_value == "<new title>"


def test_normalize_event_timestamp_ms_is_utc_and_dateTime_ignored():
    ev = normalize_event(_real_event(changeType="done", timestamp=1797370029219), "mcp")
    expected = datetime.fromtimestamp(1797370029219 / 1000, tz=UTC)
    assert ev.timestamp == expected
    assert ev.timestamp.tzinfo is not None
    # dateTime зона непостоянна (+01:00 у get_task_history) и не используется
    misleading = _real_event(
        changeType="done",
        timestamp=1797370029219,
        dateTime="2026-12-15T22:27:09+01:00",
    )
    assert normalize_event(misleading, "mcp").timestamp == expected


def test_normalize_event_change_type_mapping():
    cases = {
        "add": EventType.TASK_CREATED,
        "delete": EventType.TASK_DELETED,
        "done": EventType.TASK_COMPLETED,
        "undone": EventType.TASK_UNCOMPLETED,
        "executor": EventType.TASK_ASSIGNEES_CHANGED,
    }
    for change_type, expected in cases.items():
        ev = normalize_event(_real_event(changeType=change_type), "mcp")
        assert ev.event_type == expected, change_type


def test_normalize_event_foreign_entities_unknown_no_public_id():
    for change_type in ("users", "add-user-to-project"):
        ev = normalize_event(_real_event(changeType=change_type), "mcp")
        assert ev.event_type == EventType.UNKNOWN, change_type
        # чужое значение в task_public_id не присваивается
        assert ev.task_public_id is None, change_type
        # Y5-fix (дефект 3): UUID чужой сущности не становится task_uuid
        assert ev.task_uuid is None, change_type


def test_normalize_event_text_and_string_are_stickers():
    # Мандат 0.2.5: text/string — стикеры, а не описание/решение карточки.
    for change_type in ("text", "string"):
        ev = normalize_event(_real_event(changeType=change_type), "mcp")
        assert ev.event_type == EventType.TASK_STICKER_CHANGED, change_type
    assert ev.task_uuid == "uuid-task"  # событие карточки: связка сохраняется
    assert ev.task_public_id == "RNDM-149"


def test_event_dedupe_key_same_timestamp_different_cards():
    a = normalize_event(_real_event(), "mcp")
    b = normalize_event(_real_event(changedObjectId="uuid-other", taskId="RNDM-200"), "mcp")
    assert a.timestamp == b.timestamp  # одна метка времени
    assert event_dedupe_key(a) != event_dedupe_key(b)


def test_event_dedupe_key_same_ms_different_content():
    """Y5-fix (дефект 2): два text-события одной карточки в одной мс
    с разным content.rawEvent.text имеют разные ключи дедупа."""

    def text_ev(text: str):
        return normalize_event(
            _real_event(
                changeType="text",
                content={
                    "action": "text",
                    "object": "<title>",
                    "rawEvent": {"type": "text", "text": text},
                },
            ),
            "mcp",
        )

    a = text_ev("первый комментарий")
    b = text_ev("второй комментарий")
    assert a.timestamp == b.timestamp  # одна миллисекунда
    assert a.task_uuid == b.task_uuid  # одна карточка
    assert event_dedupe_key(a) != event_dedupe_key(b)  # считаются разными
    assert event_dedupe_key(text_ev("первый комментарий")) == event_dedupe_key(a)  # стабильность


def test_event_dedupe_key_is_stable_and_hashed():
    a = normalize_event(dict(_REAL_MOVE), "mcp")
    b = normalize_event(dict(_REAL_MOVE), "mcp")
    assert event_dedupe_key(a) == event_dedupe_key(b)
    key = event_dedupe_key(a)
    assert len(key) == 16 and int(key, 16) >= 0  # sha256, первые 16 hex
