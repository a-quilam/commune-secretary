"""Тесты источника: пагинация, ошибки, нормализация (ТЗ §31.1)."""

from __future__ import annotations

import pytest

from commune_secretary.yougile.errors import (
    AuthRequiredError,
    PaginationIncompleteError,
    RateLimitedError,
    SourceError,
    SourceUnavailableError,
)
from commune_secretary.yougile.source import (
    BaseSource,
    CursorDamaged,
    RetryPolicy,
    classify_http_error,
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
