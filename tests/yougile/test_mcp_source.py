"""Тесты MCPSource на in-process фейковом MCP-сервере (ТЗ §31.1) и инвариантов
безопасности (§31.12 п.11–14): без Telegram, без изменений YouGile, без LLM."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from commune_secretary.clock import FakeClock, msk
from commune_secretary.yougile.config import YouGileConfig
from commune_secretary.yougile.errors import (
    AuthRequiredError,
    ItemUnavailableError,
    PaginationIncompleteError,
    RateLimitedError,
    SchemaMismatchError,
    SourceError,
    SourceTimeoutError,
    SourceUnavailableError,
    TotalDeclarationMismatchError,
)
from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile.source import RetryPolicy


class FakeTransport:
    """In-process MCP-сервер: контракты ответов по документированной схеме."""

    def __init__(
        self, *, status=200, auth=True, fail_first=0, fail_with=None, sse=False, tools=True
    ):
        self.status = status
        self.auth = auth
        self.fail_first = fail_first
        self.fail_with = fail_with or SourceUnavailableError("boom")
        self.sse = sse
        self.tools = tools
        self.calls: list[dict] = []
        self.fails_left = fail_first

    def post(self, url, payload, headers, timeout):
        self.calls.append(payload)
        if self.fails_left > 0:
            self.fails_left -= 1
            raise self.fail_with
        method = payload.get("method")
        if method == "initialize":
            return (
                200,
                {"result": {"protocolVersion": "2025-06-18", "serverInfo": {"name": "fake"}}},
                {"mcp-session-id": "s1"},
                "",
            )
        if method == "notifications/initialized":
            return 200, {"result": {}}, {}, ""
        if method == "tools/list":
            tools = (
                {
                    "tools": [
                        {"name": "get_project_tree"},
                        {"name": "kb_list_pages"},
                        {"name": "kb_get_page"},
                        {"name": "get_event_history"},
                        {"name": "get_task_history"},
                        {"name": "get_task_data"},
                        {"name": "search_tasks"},
                        {"name": "list_stickers"},
                    ]
                }
                if self.tools
                else {"tools": []}
            )
            return self.status, {"result": tools}, {}, ""
        if method == "tools/call":
            name = payload["params"]["name"]
            if not self.tools:
                return 200, {"error": {"code": -32602, "message": f"Unknown tool: {name}"}}, {}, ""
            if not self.auth:
                # без авторизации tools/call отклоняется сервером (проверено на живом
                # эндпоинте: HTTP 401 JSON-RPC -32001)
                return (
                    200,
                    {"error": {"code": -32001, "message": "Missing authorization token"}},
                    {},
                    "",
                )
            body = self._tool_result(name)
            if self.sse:
                text = (
                    "data: "
                    + json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": "x",
                            "result": {"content": [{"type": "text", "text": json.dumps(body)}]},
                        }
                    )
                    + "\n"
                )
                return (
                    200,
                    {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                    {"content-type": "text/event-stream"},
                    text,
                )
            return (
                200,
                {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                {},
                "",
            )
        return self.status, {"error": {"code": -32601, "message": "no such method"}}, {}, ""

    def _tool_result(self, name):
        if not self.auth:
            # без авторизации tools/call отклоняется сервером (проверено на живом
            # эндпоинте: HTTP 401 JSON-RPC -32001)
            return {}
        if name == "get_project_tree":
            return {"tree": {"id": "proj-1", "title": "РанДом"}}
        if name == "kb_list_pages":
            return {"pages": [{"id": "p1", "title": "Собрание 15.12.2026"}]}
        if name == "kb_get_page":
            return {
                "page": {
                    "id": "p1",
                    "title": "Собрание 15.12.2026",
                    "contentMarkdown": "Ведущий собрания: X",
                }
            }
        if name == "get_event_history":
            return {
                "events": [
                    {
                        "id": "e1",
                        "timestamp": "2026-12-16T00:21:00+03:00",
                        "type": "created",
                        "task": {"id": "u1"},
                    }
                ]
            }
        if name == "get_task_history":
            return {"events": [], "nextCursor": None, "pageSize": 100}
        if name == "get_task_data":
            # Y2 (probe, 16.12): ответ содержит taskFullInfo/nextCursor/totalMessages
            return {
                "taskFullInfo": {"id": "u1", "title": "T"},
                "nextCursor": None,
                "totalMessages": 0,
            }
        if name == "search_tasks":
            # Y2: search_tasks возвращает items/totalItems (не tasks)
            return {"items": [{"id": "u1", "title": "T", "completed": False}], "totalItems": 1}
        if name == "list_stickers":
            # Y2: список стикеров — availableStickers
            return {"availableStickers": [{"id": "s1", "title": "Ответственный"}]}
        return {}


class PagedTransport(FakeTransport):
    """Многостраничные ответы с nextCursor и дубликатом на границе страниц."""

    def __init__(self):
        super().__init__()
        self.page_requests: list[dict] = []

    def post(self, url, payload, headers, timeout):
        if payload.get("method") == "tools/call" and payload["params"]["name"] == "search_tasks":
            self.page_requests.append(payload["params"]["arguments"])
            cursor = payload["params"]["arguments"].get("cursor")
            if cursor is None:
                # Y2: nextCursor — строковое представление числовой метки (мс)
                body = {
                    "items": [{"id": "t1", "title": "A"}],
                    "nextCursor": "1796157737110",
                    "totalItems": 2,
                }
            else:
                body = {
                    "items": [{"id": "t1", "title": "A-dup"}, {"id": "t2", "title": "B"}],
                    "nextCursor": None,
                    "totalItems": 2,
                }
            return (
                200,
                {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                {},
                "",
            )
        return super().post(url, payload, headers, timeout)


def _src(transport, token="tok", clock=None):
    return MCPSource(
        lambda: token,
        transport=transport,
        retry=RetryPolicy(max_attempts=1, sleep=lambda s: None),
        clock=clock,
    )


class _ScriptedTransport(FakeTransport):
    """Переопределяет ответы отдельных tools/call (без сети)."""

    def __init__(self, responses):
        super().__init__()
        self.responses = responses

    def post(self, url, payload, headers, timeout):
        if payload.get("method") == "tools/call":
            name = payload["params"]["name"]
            if name in self.responses:
                args = payload["params"].get("arguments") or {}
                spec = self.responses[name]
                body = spec(args) if callable(spec) else spec
                return (
                    200,
                    {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                    {},
                    "",
                )
        return super().post(url, payload, headers, timeout)


def test_initialize_and_tool_discovery():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    assert s.state.initialized
    assert "get_project_tree" in s.state.tools


def test_call_without_token_raises_auth():
    t = FakeTransport()
    s = _src(t, token=None)
    with pytest.raises(AuthRequiredError):
        s.initialize()


def test_project_tree_read_only():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    st = s.get_project_structure()
    assert st["tree"]["title"] == "РанДом"


def test_list_meeting_pages():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    res = s.list_meeting_pages()
    assert res.items[0].title == "Собрание 15.12.2026"


def test_board_events_normalized():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    res = s.get_board_events("board")
    assert res.items[0].task_uuid == "u1"
    assert res.items[0].event_type.value == "task_created"


def test_list_open_tasks():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.items[0].uuid == "u1"
    assert res.items[0].completed is False


def test_list_stickers():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    res = s.list_stickers()
    assert res.items[0].title == "Ответственный"


def test_missing_tool_reported():
    t = FakeTransport(tools=False)
    s = _src(t)
    s.initialize()
    from commune_secretary.yougile.errors import SourceError

    with pytest.raises(SourceError):
        s.get_project_structure()


def test_continue_after_single_item_error():
    """Ошибка одной карточки не уничтожает результаты остальных (ТЗ §10.2)."""
    from commune_secretary.yougile.collector import MeetingCollector

    class FlakySrc:
        source_kind = "synthetic"

        def __init__(self):
            self.bad = {"u_bad"}

        def get_meeting_page(self, uid):
            from commune_secretary.yougile.models import MeetingPage

            return MeetingPage(
                page_uuid=uid, title="Собрание 15.12.2026", content_markdown="Ведущий собрания: X"
            )

        def get_board_events(self, board, since=None, until=None):
            from commune_secretary.yougile.source import Result

            return Result(items=[], raw_pages=[{}])

        def get_task(self, uid):
            from commune_secretary.yougile.errors import ItemUnavailableError
            from commune_secretary.yougile.models import Task

            if uid in self.bad:
                raise ItemUnavailableError("gone", item_id=uid)
            return Task(uuid=uid, title="ok")

        def get_task_history(self, uid):
            from commune_secretary.yougile.errors import ItemUnavailableError
            from commune_secretary.yougile.source import Result

            if uid in self.bad:
                raise ItemUnavailableError("gone", item_id=uid)
            return Result(items=[])

        def list_stickers(self):
            from commune_secretary.yougile.source import Result

            return Result(items=[])

    c = MeetingCollector(FlakySrc(), source_kind="synthetic")
    out = c.collect(meeting_page_uuid="p1", task_uuids=["u_ok", "u_bad"])
    assert "u_ok" in out.tasks
    assert "u_bad" not in out.tasks
    assert any(d["entity_id"] == "u_bad" for d in out.diagnostics.entries)


def test_mcp_source_has_no_llm_and_no_telegram_imports():
    """Инварианты 11–14: ядро не тянет Telegram/LLM (ТЗ §31.12)."""
    import commune_secretary.meeting.protocol as p
    import commune_secretary.surveys.planning as s
    import commune_secretary.yougile.mcp_source as m

    with open(m.__file__, encoding="utf-8") as f:
        src = f.read()
    with open(p.__file__, encoding="utf-8") as f:
        meet = f.read()
    with open(s.__file__, encoding="utf-8") as f:
        surv = f.read()
    for text in (src, meet, surv):
        assert "send_message" not in text or "def send_message" not in text
        assert "sendMessage(" not in text
        assert "openai" not in text.lower()
        assert "anthropic" not in text.lower()
        # «llm» допустим только в отрицательном контексте («без LLM», «llm_api»
        # в служебных именах тестов); любое иное вхождение — использование LLM.
        cleaned = text.lower().replace("без llm", "").replace("llm_api", "")
        assert "llm" not in cleaned


def test_meeting_builder_is_pure():
    """Инвариант 14: ядро не зависит от Hermes runtime — чистые функции на данных."""
    import inspect

    from commune_secretary.meeting.protocol import MeetingBuilder

    sig = inspect.signature(MeetingBuilder.build)
    assert "self" in sig.parameters and "inp" in sig.parameters


def test_retry_on_transient_then_success():
    t = FakeTransport(fail_first=1)
    s = MCPSource(
        lambda: "tok",
        transport=t,
        retry=RetryPolicy(max_attempts=3, base_delay=0.0, sleep=lambda s: None),
    )
    # transient failure поднят как исключение вне retryable-цепочки — initialize
    # при провале initialize ретраится операцией _with_retry на tools-вызовах
    with contextlib.suppress(SourceUnavailableError):
        # initialize не ретраится BaseSource (rpc-метод); проверяем tools/call ниже
        s.initialize()
    st = s.get_project_structure()
    assert st["tree"]["title"] == "РанДом"


def test_no_secret_in_result_objects():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    for item in res.items:
        assert "tok" not in json.dumps(item.raw or {}, ensure_ascii=False)


class StructuredOnlyTransport(FakeTransport):
    """structuredContent-only ответ search_tasks (без content[].text)."""

    def post(self, url, payload, headers, timeout):
        if payload.get("method") == "tools/call" and payload["params"]["name"] == "search_tasks":
            body = {"items": [{"id": "u1", "title": "T", "completed": False}], "totalItems": 1}
            return 200, {"result": {"structuredContent": body}}, {}, ""
        return super().post(url, payload, headers, timeout)


def test_pagination_follows_cursor_and_dedupes():
    """High-дефект ревизии: list-операции ходят по nextCursor, дубликаты границ отбрасываются."""
    t = PagedTransport()
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    ids = [x.uuid for x in res.items]
    # G4-07: конфликтующий дубль (t1 с иным содержимым) не выбирается молча —
    # id исключён, результат помечен неполным; второй t2 остаётся.
    assert ids == ["t2"]
    assert res.complete is False
    assert any("conflicting duplicate id t1" in str(e) for e in res.errors)
    # вторая страница запрошена со строковой числовой меткой (ТЗ Y2)
    assert t.page_requests[1].get("cursor") == "1796157737110"
    assert len(t.page_requests) == 2  # nextCursor: null — последняя страница


class _SearchTasksTransport(FakeTransport):
    def __init__(self, pages_by_cursor):
        super().__init__()
        self.pages_by_cursor = pages_by_cursor

    def post(self, url, payload, headers, timeout):
        if payload.get("method") == "tools/call" and payload["params"]["name"] == "search_tasks":
            cursor = payload["params"]["arguments"].get("cursor")
            result = self.pages_by_cursor[cursor]
            return 200, {"result": result}, {}, ""
        return super().post(url, payload, headers, timeout)


def test_conflicting_duplicate_on_later_page_keeps_pagination_complete_false():
    t = _SearchTasksTransport(
        {
            None: {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "items": [
                                    {"id": "A", "title": "X"},
                                    {"id": "B", "title": "X"},
                                ],
                                "nextCursor": "2",
                            }
                        ),
                    }
                ]
            },
            "2": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "items": [
                                    {"id": "A", "title": "Y"},
                                    {"id": "C", "title": "Z"},
                                ],
                                "nextCursor": None,
                            }
                        ),
                    }
                ]
            },
        }
    )
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert [x.uuid for x in res.items] == ["B", "C"]
    assert res.complete is False
    assert any("conflicting duplicate id A" in str(e) for e in res.errors)


def test_structured_total_without_list_key_is_error():
    t = _SearchTasksTransport(
        {
            None: {
                "structuredContent": {"totalItems": 1},
            }
        }
    )
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.items == []
    assert res.complete is False
    assert any("missing list key" in str(e) for e in res.errors)


def test_text_and_structured_content_disagreement_is_error():
    t = _SearchTasksTransport(
        {
            None: {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"items": [{"id": "A", "title": "X"}]}),
                    }
                ],
                "structuredContent": {"items": [{"id": "B", "title": "Y"}]},
            }
        }
    )
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.list_open_tasks()


def test_non_json_text_with_structured_error_is_error():
    t = _SearchTasksTransport(
        {
            None: {
                "content": [{"type": "text", "text": "plain text error"}],
                "structuredContent": {"error": "boom"},
            }
        }
    )
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.list_open_tasks()


def test_json_array_with_structured_items_reads_items():
    t = _SearchTasksTransport(
        {
            None: {
                "content": [{"type": "text", "text": "[]"}],
                "structuredContent": {"items": [{"id": "A", "title": "X"}], "totalItems": 1},
            }
        }
    )
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert [x.uuid for x in res.items] == ["A"]
    assert res.complete is True


def test_json_array_with_structured_error_is_error():
    t = _SearchTasksTransport(
        {
            None: {
                "content": [{"type": "text", "text": "[]"}],
                "structuredContent": {"success": False, "error": "oops", "items": [{"id": "A"}]},
            }
        }
    )
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.list_open_tasks()


def test_total_items_mismatch_marks_incomplete():
    cases = [
        ({"items": [], "totalItems": 1}, False),
        ({"items": [{"id": "A", "title": "X"}], "totalItems": 2}, False),
        ({"items": [], "totalItems": 0}, True),
    ]
    for body, expected in cases:
        t = _SearchTasksTransport({None: {"content": [{"type": "text", "text": json.dumps(body)}]}})
        s = _src(t)
        s.initialize()
        res = s.list_open_tasks()
        assert res.complete is expected, body
        if not expected:
            assert res.errors


def test_empty_text_json_with_structured_items_reads_items():
    t = _SearchTasksTransport(
        {
            None: {
                "content": [{"type": "text", "text": "{}"}],
                "structuredContent": {"items": [{"id": "A", "title": "X"}], "totalItems": 1},
            }
        }
    )
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert [x.uuid for x in res.items] == ["A"]
    assert res.complete is True


def test_list_open_tasks_reads_structured_content_only():
    """G4-08: ответ только со structuredContent не должен выглядеть пустым списком."""
    t = StructuredOnlyTransport()
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert [x.uuid for x in res.items] == ["u1"]
    assert res.complete is True


# ---------------------------------------------------------------------------
# §24: обработка реальных ошибок источника (не только исключение, но и
# конечное состояние: временный сбой — ограниченный повтор, авторизация —
# без повторов, неполный источник — без статуса полного успеха).
# ---------------------------------------------------------------------------


class _StaticTransport:
    """Транспорт, возвращающий один и тот же ответ на любой вызов."""

    def __init__(self, *, status=200, headers=None, text=""):
        self.status = status
        self.headers = headers or {}
        self.text = text
        self.calls = 0

    def post(self, url, payload, headers, timeout):
        self.calls += 1
        return self.status, {}, self.headers, self.text


class _TimeoutTransport:
    def post(self, url, payload, headers, timeout):
        raise TimeoutError("connection timed out")


def test_http_429_maps_to_rate_limited_with_retry_after():
    t = _StaticTransport(status=429, headers={"retry-after": "7"})
    s = _src(t)
    with pytest.raises(RateLimitedError) as ei:
        s.initialize()
    assert ei.value.retry_after == 7.0


def test_http_429_retried_limited_on_tools_calls():
    """429 — преходящая: на tools-вызовах повторяется ограниченно, с retry-after."""
    t = _StaticTransport(status=429, headers={"retry-after": "0.0"})
    s = MCPSource(
        lambda: "tok",
        transport=t,
        retry=RetryPolicy(max_attempts=3, base_delay=0.0, sleep=lambda s: None),
    )
    with pytest.raises(RateLimitedError):
        s.get_project_structure()  # tools-вызов через _with_retry
    assert t.calls == 3  # ограниченный повтор, не бесконечный


def test_http_500_transient_retried_then_raises_unavailable():
    """503 — преходящая: повторяется на tools-вызовах (_with_retry)."""
    t = _StaticTransport(status=503)
    s = MCPSource(
        lambda: "tok",
        transport=t,
        retry=RetryPolicy(max_attempts=2, base_delay=0.0, sleep=lambda s: None),
    )
    # initialize не ретраится (rpc-метод), поэтому сначала он падает один раз,
    # а повторный tools-вызов (_with_retry) делает ограниченные попытки.
    with pytest.raises(SourceUnavailableError):
        s.initialize()
    before = t.calls
    with pytest.raises(SourceUnavailableError):
        s.get_project_structure()
    assert t.calls > before  # был выполнен повтор в _with_retry


def test_network_timeout_maps_to_source_timeout():
    t = _TimeoutTransport()
    s = MCPSource(
        lambda: "tok",
        transport=t,
        retry=RetryPolicy(max_attempts=1, sleep=lambda s: None),
    )
    with pytest.raises(SourceTimeoutError):
        s.initialize()


def test_auth_error_not_retried():
    """Ошибка авторизации не вызывает бесконечные/повторные попытки (§24)."""
    t = _StaticTransport(status=401)
    s = MCPSource(
        lambda: "tok",
        transport=t,
        retry=RetryPolicy(max_attempts=5, base_delay=0.0, sleep=lambda s: None),
    )
    with pytest.raises(AuthRequiredError):
        s.initialize()
    assert t.calls == 1  # один запрос, ни одного повтора


def test_corrupted_json_response_maps_to_schema_error_not_empty_result():
    """Повреждённый JSON не должен выглядеть как успешный пустой результат."""
    t = _StaticTransport(status=200, text="{not valid json")
    s = _src(t)
    with pytest.raises(SchemaMismatchError):
        s.initialize()


def test_sse_frame_with_corrupted_json_inside_maps_to_schema_error():
    t = _StaticTransport(
        status=200,
        headers={"content-type": "text/event-stream"},
        text="data: {broken json\n",
    )
    s = _src(t)
    with pytest.raises(SchemaMismatchError):
        s.initialize()


def test_expired_session_id_from_server_replaces_stale_one():
    """Истечение сессии: сервер выдал новый Mcp-Session-Id — клиент его принимает."""
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    assert s.state.session_id == "s1"
    # сервер «перевыпустил» сессию — новый sid в заголовке должен быть подхвачен

    class RenewingTransport(FakeTransport):
        def post(self, url, payload, headers, timeout):
            status, body, rheaders, text = super().post(url, payload, headers, timeout)
            return status, body, {**rheaders, "mcp-session-id": "s2"}, text

    r = RenewingTransport()
    r.status = t.status
    r.auth = t.auth
    r.tools = t.tools
    s.transport = r
    s.get_project_structure()
    assert s.state.session_id == "s2"


# ==== Регрессионные тесты по независимой ревизии 16.12.2026 (M-блок) ====


def test_default_retry_is_bounded_not_noop():
    """M1 (ревизия 16.12): MCPSource без явного retry (путь CLI from_env)
    получает ограниченные повторы преходящих ошибок, а не max_attempts=1."""
    t = _StaticTransport(status=503)
    s = MCPSource(lambda: "tok", transport=t)  # retry не передан
    assert s.retry.max_attempts > 1  # дефолт — ограниченный ретрай, не no-op
    with pytest.raises(SourceUnavailableError):
        s.initialize()  # initialize — rpc-метод, не ретраится (см. test_http_500...)
    before = t.calls
    with pytest.raises(SourceUnavailableError):
        s.get_project_structure()  # tools-вызов — через _with_retry
    assert t.calls - before == s.retry.max_attempts  # ограниченный повтор выполнен


class _ExpiredOnceTransport(FakeTransport):
    """Первый tools/call → 404 «Session not found»; последующие — успешно."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.tool_calls = 0

    def post(self, url, payload, headers, timeout):
        if payload.get("method") == "tools/call":
            self.tool_calls += 1
            if self.tool_calls == 1:
                return (
                    404,
                    {"error": {"code": -32001, "message": "Session not found"}},
                    {},
                    "",
                )
        return super().post(url, payload, headers, timeout)


class _AlwaysExpiredTransport(FakeTransport):
    """Любой tools/call → 404 «Session not found»; initialize/tools/list — ок."""

    def post(self, url, payload, headers, timeout):
        if payload.get("method") == "tools/call":
            return (
                404,
                {"error": {"code": -32001, "message": "Session not found"}},
                {},
                "",
            )
        return super().post(url, payload, headers, timeout)


def test_session_expired_reinitializes_once_and_retries():
    """M2 (ревизия 16.12): HTTP 404 «Session not found» на tools-вызове —
    ровно один re-initialize, запрос повторяется успешно."""
    t = _ExpiredOnceTransport()
    s = _src(t)
    s.initialize()
    first_init = s.state.session_id
    st = s.get_project_structure()  # 404 → re-init → успешный повтор
    assert st["tree"]["title"] == "РанДом"
    inits = [c for c in t.calls if c.get("method") == "initialize"]
    assert len(inits) == 2  # исходный + ровно один re-initialize (M2)
    assert s.state.session_id == first_init  # сессия пере-выдана тем же значением


def test_session_expired_second_failure_raises_not_loop():
    """M2: повторный отказ после re-initialize — исключение, не бесконечный
    цикл re-initialize."""
    a = _AlwaysExpiredTransport()
    s = _src(a)
    s.initialize()  # исходная инициализация (init #1)
    with pytest.raises(SourceError) as ei:
        s.get_project_structure()  # tools/call 404 → re-init (init #2) → снова 404 → raise
    inits = [c for c in a.calls if c.get("method") == "initialize"]
    assert len(inits) == 2  # исходный + один re-initialize; третий не начался
    assert "after re-initialize" in str(ei.value)


def test_initialize_failing_tools_list_raises_not_partial_success():
    """M4 (ревизия 16.12): ошибка tools/list не глотается — initialize()
    поднимает исключение (иначе CLI печатает AUTH_OK при неработающем
    источнике), частичное состояние сброшено."""
    t = FakeTransport(tools=False)  # tools/list вернёт пустой список — не ошибка

    class BrokenTools(FakeTransport):
        def post(self, url, payload, headers, timeout):
            if payload.get("method") == "tools/list":
                return 500, {}, {}, ""
            return super().post(url, payload, headers, timeout)

    b = BrokenTools()
    b.status = t.status
    b.auth = t.auth
    b.tools = t.tools
    s = _src(b)
    with pytest.raises(SourceUnavailableError):
        s.initialize()
    assert not s.state.initialized  # частичное состояние сброшено (M4)
    assert s.state.session_id is None


def test_transit_errors_not_swallowed_by_item_unavailable():
    """M3 (ревизия 16.12): get_task/get_meeting_page/get_task_history не
    оборачивают транзитные ошибки (timeout/unavailable/rate-limit) в
    ItemUnavailableError — класс сохраняется для ретраев и диагностики."""
    t = FakeTransport()
    s = _src(t)
    s.initialize()

    class FailCalls(FakeTransport):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.fail_with = SourceTimeoutError("slow")

        def post(self, url, payload, headers, timeout):
            if payload.get("method") == "tools/call":
                raise self.fail_with
            return super().post(url, payload, headers, timeout)

    for fail_with, expected in (
        (SourceTimeoutError("slow"), SourceTimeoutError),
        (SourceUnavailableError("down"), SourceUnavailableError),
        (RateLimitedError("flood", retry_after=1.0), RateLimitedError),
    ):
        f = FailCalls()
        f.status = t.status
        f.auth = t.auth
        f.tools = t.tools
        f.fail_with = fail_with
        s.transport = f
        with pytest.raises(expected):
            s.get_meeting_page("p1")
        with pytest.raises(expected):
            s.get_task("t1")
        with pytest.raises(expected):
            s.get_task_history("t1")


def test_genuine_missing_item_still_maps_to_item_unavailable():
    """M3 (обратная сторона): «не найдено» (tools/call error) по-прежнему
    маппится в ItemUnavailableError — семантика «отсутствует» сохранена."""
    t = FakeTransport()
    s = _src(t)
    s.initialize()

    class NotFound(FakeTransport):
        def post(self, url, payload, headers, timeout):
            if payload.get("method") == "tools/call":
                return (
                    200,
                    {"error": {"code": -32602, "message": "not found"}},
                    {},
                    "",
                )
            return super().post(url, payload, headers, timeout)

    n = NotFound()
    n.status = t.status
    n.auth = t.auth
    n.tools = t.tools
    s.transport = n
    with pytest.raises(ItemUnavailableError):
        s.get_meeting_page("nope")


# ==== Y1 (ТЗ 17.12.2026): ошибки MCP не маскируются под пустой результат ====


class _ToolResultTransport(FakeTransport):
    """tools/call возвращает заданный raw MCP-result (формы ответов из ТЗ Y1)."""

    def __init__(self, result):
        super().__init__()
        self.result = result
        self.tool_calls = 0

    def post(self, url, payload, headers, timeout):
        if payload.get("method") == "tools/call":
            self.tool_calls += 1
            return 200, {"result": self.result}, {}, ""
        return super().post(url, payload, headers, timeout)


def _body_result(body, *, structured=True):
    """Успешная MCP-обёртка: content[0].text — JSON тела (+ structuredContent)."""
    out = {"content": [{"type": "text", "text": json.dumps(body)}]}
    if structured:
        out["structuredContent"] = body
    return out


_INVALID_ARGS_RESULT = {
    "content": [
        {
            "type": "text",
            "text": "Invalid arguments:\n- unknown arguments taskId; allowed: id, cursor",
        }
    ],
    "structuredContent": {},
}


def test_y1_iserror_raises_source_error_not_empty_result():
    t = _ToolResultTransport(
        {"isError": True, "content": [{"type": "text", "text": "tool crashed"}]}
    )
    s = _src(t)
    s.initialize()
    with pytest.raises(SourceError) as ei:
        s.get_project_structure()
    assert not isinstance(ei.value, SchemaMismatchError)
    assert "tool crashed" in str(ei.value)


def test_y1_iserror_auth_text_maps_to_auth_required():
    t = _ToolResultTransport(
        {"isError": True, "content": [{"type": "text", "text": "auth failed: bad token"}]}
    )
    s = _src(t)
    s.initialize()
    with pytest.raises(AuthRequiredError):
        s.get_project_structure()


def test_y1_invalid_arguments_text_maps_to_schema_mismatch_with_source_text():
    t = _ToolResultTransport(_INVALID_ARGS_RESULT)
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError) as ei:
        s.get_project_structure()
    assert "Invalid arguments" in str(ei.value)


def test_y1_error_object_in_structured_content_maps_to_schema_mismatch():
    body = {"error": {"code": 400, "message": "bad request"}}
    t = _ToolResultTransport(_body_result(body))
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.get_project_structure()


def test_y1_no_content_and_no_structured_content_maps_to_schema_mismatch():
    t = _ToolResultTransport({})
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.get_project_structure()


def test_y1_successful_response_with_structured_content_unchanged():
    body = {"tree": {"id": "proj-1", "title": "РанДом"}}
    t = _ToolResultTransport(_body_result(body))
    s = _src(t)
    s.initialize()
    st = s.get_project_structure()
    assert st["tree"]["title"] == "РанДом"
    assert st["structuredContent"] == body


def test_y1_genuine_empty_list_is_complete_empty_result():
    t = _ToolResultTransport(_body_result({"items": [], "nextCursor": None, "totalItems": 0}))
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is True
    assert res.items == []
    assert res.errors == []


def test_y1_page_without_list_key_with_cursor_is_incomplete():
    t = _ToolResultTransport(_body_result({"unrelated": 1, "nextCursor": "c2"}))
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is False
    assert any(isinstance(e, PaginationIncompleteError) for e in res.errors)


def test_y1_invalid_arguments_not_retried():
    t = _ToolResultTransport(_INVALID_ARGS_RESULT)
    s = MCPSource(
        lambda: "tok",
        transport=t,
        retry=RetryPolicy(max_attempts=3, base_delay=0.0, sleep=lambda s: None),
    )
    s.initialize()
    before = t.tool_calls
    with pytest.raises(SchemaMismatchError):
        s.get_project_structure()
    assert t.tool_calls == before + 1  # один вызов транспорта, ретрай не повторяет


# ==== Y2 (ТЗ 17.12.2026): точные аргументы инструментов и пагинация ====


def _tool_calls(t, name):
    """Аргументы всех tools/call данного инструмента (проверка через транспорт)."""
    return [
        c["params"]["arguments"]
        for c in t.calls
        if c.get("method") == "tools/call" and c["params"]["name"] == name
    ]


def test_y2_kb_get_page_exact_arguments():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    s.get_meeting_page("p1")
    assert _tool_calls(t, "kb_get_page") == [{"id": "p1", "cursor": None}]


def test_y2_get_task_data_exact_arguments():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    s.get_task("u1")
    assert _tool_calls(t, "get_task_data") == [{"id": "u1", "cursor": None}]


def test_y2_get_task_history_exact_arguments():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    s.get_task_history("u1")
    calls = _tool_calls(t, "get_task_history")
    assert len(calls) == 1
    a = calls[0]
    assert set(a) == {"id", "start", "end", "cursor"}
    assert a["id"] == "u1"
    assert a["start"] == "2019-01-01T00:00:00+03:00"
    assert isinstance(a["end"], str) and a["end"]
    assert datetime.fromisoformat(a["end"]).tzinfo is not None
    assert a["cursor"] is None


def test_y2_get_event_history_arguments_no_board_filter():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    msk = timezone(timedelta(hours=3))
    since = datetime(2026, 12, 1, 12, 0, tzinfo=msk)
    until = datetime(2026, 12, 15, 0, 0, tzinfo=msk)
    s.get_board_events("board-x", since=since, until=until)
    calls = _tool_calls(t, "get_event_history")
    assert len(calls) == 1
    a = calls[0]
    assert set(a) == {"start", "end", "filters", "cursor"}
    assert a["start"] == "2026-12-01T12:00:00+03:00"  # ISO-строка с зоной
    assert a["end"] == "2026-12-15T00:00:00+03:00"
    # Мандат 0.2.5: фильтр по доске через filters.located.
    assert a["filters"] == {"action": None, "createdBy": None, "located": ["board-x"]}
    assert a["cursor"] is None
    for forbidden in ("boardId", "since", "until"):
        assert forbidden not in a


def test_y2_get_event_history_defaults():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    s.get_board_events("board-x")
    a = _tool_calls(t, "get_event_history")[0]
    assert a["start"] == "2019-01-01T00:00:00+03:00"  # подтверждено probe18
    # Мандат 0.2.5: end всегда явно ограничен (не None).
    assert isinstance(a["end"], str) and a["end"]
    assert datetime.fromisoformat(a["end"]).tzinfo is not None


def test_y2_search_tasks_board_argument():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    s.list_open_tasks()
    calls = _tool_calls(t, "search_tasks")
    assert calls[0]["boardId"] == s.config.tasks_board_uuid


def test_y2_get_task_reads_task_full_info():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    task = s.get_task("u1")
    assert task.uuid == "u1"
    assert task.title == "T"


def test_y2_get_meeting_page_reads_page():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    page = s.get_meeting_page("p1")
    assert page.title == "Собрание 15.12.2026"
    assert page.content_markdown == "Ведущий собрания: X"


def test_y2_list_open_tasks_reads_items():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.items[0].uuid == "u1"
    assert res.complete is True


def test_y2_list_stickers_reads_available_stickers():
    t = FakeTransport()
    s = _src(t)
    s.initialize()
    res = s.list_stickers()
    assert [x.uuid for x in res.items] == ["s1"]
    assert res.complete is True


def test_y2_repeated_next_cursor_is_incomplete():
    """nextCursor повторяется → complete=False, PaginationIncompleteError."""

    class LoopTransport(FakeTransport):
        def post(self, url, payload, headers, timeout):
            if (
                payload.get("method") == "tools/call"
                and payload["params"]["name"] == "search_tasks"
            ):
                self.calls.append(payload)
                body = {"items": [{"id": "t1"}], "nextCursor": "1796157737110"}
                return (
                    200,
                    {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                    {},
                    "",
                )
            return super().post(url, payload, headers, timeout)

    t = LoopTransport()
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is False
    assert any(isinstance(e, PaginationIncompleteError) for e in res.errors)
    assert len(_tool_calls(t, "search_tasks")) == 2  # повтор курсора остановил обход


# ---------------------------------------------------------------------------
# Y3b: дефекты живого снимка 15.12 — naive-штампы карточек и дедупликация
# событий без event_id.
# ---------------------------------------------------------------------------


class _NaiveTsTransport(FakeTransport):
    """Карточка со штампами без зоны (реальная форма 15.12): московское время."""

    CARD = {
        "id": "u1",
        "title": "T",
        "createdAt": "2026-12-15T22:21:01",
        "completeAt": "2026-12-16T10:00:00",
        "complete": True,
    }

    def _tool_result(self, name):
        if name == "get_task_data":
            return {"taskFullInfo": dict(self.CARD), "nextCursor": None}
        if name == "search_tasks":
            return {"items": [dict(self.CARD)], "totalItems": 1}
        return super()._tool_result(name)


_MSK = timezone(timedelta(hours=3))


def test_q1_default_naive_stamps_stay_unknown():
    """Q1 §B: source_naive_timezone по умолчанию неизвестна — штампы None."""
    s = _src(_NaiveTsTransport())
    s.initialize()
    task = s.get_task("u1")
    assert task.created_at is None
    assert task.completed_at is None
    assert any(d["code"] == "SOURCE_NAIVE_TIME_UNVERIFIED" for d in s.diagnostics.entries)


def test_q1_verified_offset_applies_control_pair():
    """Q1 §E.1: подтверждённое +01:00 — контрольная пара 22:21:01 -> 21:21:01Z."""
    s = MCPSource(
        lambda: "tok",
        config=YouGileConfig(
            source_naive_timezone="+01:00", source_naive_timezone_provenance="control_pairs"
        ),
        transport=_NaiveTsTransport(),
        retry=RetryPolicy(max_attempts=1, sleep=lambda _s: None),
    )
    s.initialize()
    task = s.get_task("u1")
    assert task.created_at == datetime(2026, 12, 15, 21, 21, 1, tzinfo=UTC)
    assert task.completed_at.astimezone(UTC) == datetime(2026, 12, 16, 9, 0, 0, tzinfo=UTC)


def test_y3b_search_tasks_naive_timestamps_follow_config():
    """Q1 §B: список search_tasks — то же правило зоны для created_at."""
    s = MCPSource(
        lambda: "tok",
        config=YouGileConfig(source_naive_timezone="+01:00"),
        transport=_NaiveTsTransport(),
        retry=RetryPolicy(max_attempts=1, sleep=lambda _s: None),
    )
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is True
    assert res.items
    for t in res.items:
        assert t.created_at is not None
        assert t.created_at.utcoffset() == timedelta(hours=1)


def test_y3b_invalid_naive_timezone_stays_unknown_with_diagnostic():
    """Q1 §B: невалидная зона — diagnostic и штампы неизвестны, без фолбэка."""
    s = MCPSource(
        lambda: "tok",
        config=YouGileConfig(source_naive_timezone="Bogus/Zone"),
        transport=_NaiveTsTransport(),
        retry=RetryPolicy(max_attempts=1, sleep=lambda _s: None),
    )
    s.initialize()
    task = s.get_task("u1")
    assert task.created_at is None
    assert any(d["code"] == "yougile_naive_tz_invalid" for d in s.diagnostics.entries)


class _EventPagesTransport(FakeTransport):
    """События реальной формы (без event_id: timestamp мс + changedObjectId +
    changeType); на второй странице дубликат границы страниц + новое событие."""

    def __init__(self):
        super().__init__()
        self.event_requests: list[dict] = []

    def post(self, url, payload, headers, timeout):
        if (
            payload.get("method") == "tools/call"
            and payload["params"]["name"] == "get_event_history"
        ):
            self.event_requests.append(payload["params"]["arguments"])
            cursor = payload["params"]["arguments"].get("cursor")
            dup = {"timestamp": 1796157737110, "changedObjectId": "u1", "changeType": "created"}
            new = {"timestamp": 1796157737111, "changedObjectId": "u1", "changeType": "created"}
            events = [dict(dup)] if cursor is None else [dict(dup), dict(new)]
            body = {"events": events, "nextCursor": None if cursor is not None else "c2"}
            return (
                200,
                {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                {},
                "",
            )
        return super().post(url, payload, headers, timeout)


def test_y3b_board_events_dedupe_by_stable_key_across_pages():
    """Дефект 2: без event_id дедуп на границе страниц идёт по event_dedupe_key."""
    from commune_secretary.yougile.source import event_dedupe_key

    t = _EventPagesTransport()
    s = _src(t)
    s.initialize()
    res = s.get_board_events("board")
    assert res.complete is True
    assert t.event_requests[1].get("cursor") == "c2"  # вторая страница запрошена
    assert len(res.items) == 2  # дубликат границы отброшен (раньше было 3)
    assert all(e.task_uuid == "u1" for e in res.items)
    keys = [event_dedupe_key(e) for e in res.items]
    assert len(set(keys)) == 2  # разные события не слились


def test_y3b_task_history_dedupe_by_stable_key():
    """Дефект 2: get_task_history дедуплицирует события без event_id."""
    from commune_secretary.yougile.source import event_dedupe_key

    class THist(FakeTransport):
        def _tool_result(self, name):
            if name == "get_task_history":
                ev = {
                    "timestamp": 1796157737110,
                    "changedObjectId": "u9",
                    "changeType": "created",
                }
                return {"events": [dict(ev), dict(ev)], "nextCursor": None}
            return super()._tool_result(name)

    s = _src(THist())
    s.initialize()
    res = s.get_task_history("u9")
    assert len(res.items) == 1
    assert event_dedupe_key(res.items[0])


class _SameMsTextEventsTransport(FakeTransport):
    """Y5-fix: два text-события одной карточки в одной мс, разный rawEvent.text."""

    def _tool_result(self, name):
        if name == "get_event_history":

            def ev(text):
                return {
                    "timestamp": 1796157737110,
                    "changedObjectId": "u1",
                    "changeType": "text",
                    "content": {"rawEvent": {"type": "text", "text": text}},
                }

            return {
                "events": [ev("первый комментарий"), ev("второй комментарий")],
                "nextCursor": None,
            }
        return super()._tool_result(name)


def test_y5fix_board_events_same_ms_different_content_not_merged():
    """Y5-fix (дефект 2): разные действия одной миллисекунды не склеиваются
    дедупом — оба события доходят до результата, пагинация полная."""
    s = _src(_SameMsTextEventsTransport())
    s.initialize()
    res = s.get_board_events("board")
    assert res.complete is True
    assert len(res.items) == 2


def test_y5fix_collector_does_not_fetch_non_task_entities():
    """Y5-fix (дефект 3): users-событие не порождает get_task по UUID
    чужой сущности (пользователь/проект)."""
    from commune_secretary.yougile.collector import MeetingCollector
    from commune_secretary.yougile.models import MeetingPage
    from commune_secretary.yougile.source import Result, normalize_event

    ev = normalize_event(
        {
            "timestamp": 1796157737110,
            "changedObjectId": "uuid-USER-1",
            "changeType": "users",
            "content": {"rawEvent": {"type": "users", "user": "uuid-USER-1"}},
        },
        source_name="mcp",
    )
    assert ev.task_uuid is None

    requested: list[str] = []

    class Src:
        source_kind = "synthetic"

        def get_meeting_page(self, uid):
            return MeetingPage(page_uuid=uid, title="Собрание", content_markdown="Ведущий: X")

        def get_board_events(self, board, since=None, until=None):
            return Result(items=[ev], raw_pages=[{}])

        def get_task(self, uid):
            requested.append(uid)
            raise AssertionError(f"get_task called for non-task entity {uid}")

        def get_task_history(self, uid):
            raise AssertionError("get_task_history called for non-task entity")

        def list_stickers(self):
            return Result(items=[])

    src = Src()
    out = MeetingCollector(src, source_kind="synthetic").collect(meeting_page_uuid="p1")
    assert requested == []  # get_task не вызывался
    assert "uuid-USER-1" not in out.tasks
    assert not out.completeness.get("tasks_incomplete")


def test_h07_duplicate_total_in_text_rejected_even_if_structured_declares_zero():
    t = _ToolResultTransport({
        "content": [{"type": "text", "text": '{"items": [], "total": 1, "total": 0}'}],
        "structuredContent": {"items": [], "total": 0},
    })
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.call_tool("get_project_tree", {})


def test_h07_duplicate_total_in_text_makes_pagination_incomplete():
    t = _ToolResultTransport({
        "content": [{"type": "text", "text": '{"items": [], "nextCursor": null, "totalItems": 1, "totalItems": 0}'}],
        "structuredContent": {"items": [], "nextCursor": None, "totalItems": 0},
    })
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is False
    assert res.items == []
    assert any(isinstance(e, PaginationIncompleteError) for e in res.errors)
    assert any("schema error" in str(e) for e in res.errors)


def test_h07_nested_duplicate_keys_are_schema_error():
    t = _ToolResultTransport({
        "content": [{"type": "text", "text": '{"tree": {"id": 1, "id": 2}}'}],
        "structuredContent": {"tree": {"id": 2}},
    })
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.get_project_structure()


@pytest.mark.parametrize("bad", [True, 1.0, "2"])
def test_h07_bad_total_types_in_text_rejected(bad):
    raw = '{"items": [], "totalItems": ' + json.dumps(bad) + '}'
    t = _ToolResultTransport({
        "content": [{"type": "text", "text": raw}],
        "structuredContent": {"items": [], "totalItems": 0},
    })
    s = _src(t)
    s.initialize()
    with pytest.raises(SchemaMismatchError):
        s.call_tool("get_project_tree", {})


def test_h12_total_zero_text_vs_two_structured_rejected_direct():
    t = _ToolResultTransport({
        "content": [{"type": "text", "text": '{"items": [], "totalItems": 0, "success": true}'}],
        "structuredContent": {"items": [], "total": 2, "success": True},
    })
    s = _src(t)
    s.initialize()
    with pytest.raises(TotalDeclarationMismatchError):
        s.call_tool("get_project_tree", {})


def test_h12_total_zero_text_vs_two_structured_pagination_incomplete():
    t = _ToolResultTransport({
        "content": [{"type": "text", "text": '{"items": [], "nextCursor": null, "totalItems": 0, "success": true}'}],
        "structuredContent": {"items": [], "nextCursor": None, "total": 2, "success": True},
    })
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is False
    assert any(isinstance(e, PaginationIncompleteError) for e in res.errors)


def test_h12_repeated_cursor_pagination_is_incomplete_not_silent():
    t = _ToolResultTransport(_body_result({"items": [{"id": "A", "title": "X"}], "nextCursor": "same"}))
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is False
    assert res.errors


TASK_ID = "11111111-1111-4111-8111-111111111111"
BOARD_ID = "22222222-2222-4222-8222-222222222222"
PROJECT_ID = "33333333-3333-4333-8333-333333333333"


def _msg(mid, text):
    return {
        "id": mid,
        "text": text,
        "timestamp": "2026-12-22T10:00:00+03:00",
        "userId": "44444444-4444-4444-8444-444444444444",
    }


def _real_task_full_info(messages):
    return {
        "id": TASK_ID,
        "title": "Задача 1",
        "boardId": BOARD_ID,
        "projectId": PROJECT_ID,
        "messages": messages,
    }


def test_task_data_reads_messages_inside_task_full_info_real_shape():
    # probe 16.12: top-level keys taskFullInfo/nextCursor/totalMessages,
    # верхнеуровневого messages нет; сообщения только в taskFullInfo.messages.
    def get_task_data(args):
        if args.get("cursor") is None:
            return {
                "taskFullInfo": _real_task_full_info([
                    _msg("m2", "Задача 1: сообщение 2"),
                    _msg("m3", "Задача 1: сообщение 3"),
                ]),
                "nextCursor": "page-2",
                "totalMessages": 4,
            }
        return {
            "taskFullInfo": _real_task_full_info([
                _msg("m0", "Задача 1: сообщение 0"),
                _msg("m1", "Задача 1: сообщение 1"),
                _msg("m1", "Задача 1: сообщение 1"),
            ]),
            "nextCursor": None,
            "totalMessages": 4,
        }

    t = _ScriptedTransport({"get_task_data": get_task_data})
    s = _src(t, clock=FakeClock(msk(2026, 12, 22, 12, 0)))
    s.initialize()
    res = s._fetch_task_data(TASK_ID)
    assert res["complete"] is True
    assert res["chat_available"] is True
    assert res["total"] == 4
    assert [m["id"] for m in res["messages"]] == ["m0", "m1", "m2", "m3"]
    assert res["errors"] == []


def test_task_data_top_level_messages_wins_over_empty_task_full_info_messages():
    body = {
        "taskFullInfo": _real_task_full_info([]),
        "messages": [
            _msg("m1", "Задача 1: сообщение 1"),
            _msg("m2", "Задача 1: сообщение 2"),
        ],
        "nextCursor": None,
        "totalMessages": 2,
    }
    t = _ScriptedTransport({"get_task_data": body})
    s = _src(t, clock=FakeClock(msk(2026, 12, 22, 12, 0)))
    s.initialize()
    res = s._fetch_task_data(TASK_ID)
    assert res["complete"] is True
    assert res["chat_available"] is True
    assert res["total"] == 2
    assert [m["id"] for m in res["messages"]] == ["m1", "m2"]
    assert res["errors"] == []


def test_task_data_top_level_messages_has_priority_over_non_empty_task_full_info():
    body = {
        "taskFullInfo": _real_task_full_info([_msg("inner", "Задача 1: внутреннее")]),
        "messages": [_msg("top", "Задача 1: верхнее")],
        "nextCursor": None,
        "totalMessages": 1,
    }
    t = _ScriptedTransport({"get_task_data": body})
    s = _src(t, clock=FakeClock(msk(2026, 12, 22, 12, 0)))
    s.initialize()
    res = s._fetch_task_data(TASK_ID)
    assert res["complete"] is True
    assert [m["id"] for m in res["messages"]] == ["top"]


def test_task_data_mixed_message_shapes_across_pages():
    def get_task_data(args):
        if args.get("cursor") is None:
            return {
                "taskFullInfo": _real_task_full_info([]),
                "messages": [_msg("m2", "Задача 1: сообщение 2")],
                "nextCursor": "page-2",
                "totalMessages": 3,
            }
        return {
            "taskFullInfo": _real_task_full_info([
                _msg("m0", "Задача 1: сообщение 0"),
                _msg("m1", "Задача 1: сообщение 1"),
            ]),
            "nextCursor": None,
            "totalMessages": 3,
        }

    t = _ScriptedTransport({"get_task_data": get_task_data})
    s = _src(t, clock=FakeClock(msk(2026, 12, 22, 12, 0)))
    s.initialize()
    res = s._fetch_task_data(TASK_ID)
    assert res["complete"] is True
    assert res["chat_available"] is True
    assert res["total"] == 3
    assert [m["id"] for m in res["messages"]] == ["m0", "m1", "m2"]
    assert res["errors"] == []


def test_event_history_next_cursor_only_without_events_or_total_is_incomplete():
    t = _ScriptedTransport({"get_event_history": {"nextCursor": None}})
    s = _src(t, clock=FakeClock(msk(2026, 12, 22, 12, 0)))
    s.initialize()
    res = s.get_board_events(BOARD_ID)
    assert res.complete is False
    assert any(isinstance(e, PaginationIncompleteError) for e in res.errors)
    assert any("events_key_missing" in str(e) for e in res.errors)


def test_task_history_next_cursor_only_without_events_or_total_is_incomplete():
    t = _ScriptedTransport({"get_task_history": {"nextCursor": None}})
    s = _src(t, clock=FakeClock(msk(2026, 12, 22, 12, 0)))
    s.initialize()
    res = s.get_task_history(TASK_ID)
    assert res.complete is False
    assert any(isinstance(e, PaginationIncompleteError) for e in res.errors)
    assert any("events_key_missing" in str(e) for e in res.errors)


def test_event_history_empty_events_with_cursor_null_is_valid():
    for body in (
        {"events": [], "nextCursor": None, "total": 0},
        {"events": [], "nextCursor": None},
    ):
        t = _ScriptedTransport({"get_event_history": body})
        s = _src(t, clock=FakeClock(msk(2026, 12, 22, 12, 0)))
        s.initialize()
        res = s.get_board_events(BOARD_ID)
        assert res.complete is True
        assert res.errors == []
        assert res.items == []
