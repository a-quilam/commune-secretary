"""Интеграция 0.2.5 (карточка 5/5): Rich-протокол + digest + backup hook.

Синтетические фикстуры; без сети. Проверяем боевой контур публикации 06:00:
сборка doc -> digests (LLM/cache/fallback) -> Rich/strict text -> delivery,
а также fire-and-forget hook недельного бэкапа после доставки протокола.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace

import pytest

from commune_secretary.clock import FakeClock
from commune_secretary.meeting import digest as digest_mod
from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile.models import (
    BoardEvent,
    CardCoverage,
    CardData,
    EventType,
    Task,
)
from commune_secretary.yougile.source import Result, RetryPolicy
from tests.fake_env import TelegramError
from tests.test_yougile_pilot import (
    CHAT,
    COL_NEW,
    COL_WORK,
    THREAD,
    FakeSource,
    make_pilot,
    msk,
)

UUID_Q = "11111111-2222-3333-4444-555555555555"


def _set_team_base(p, base: str | None) -> None:
    p.config = replace(p.config, team_base=base)


def _coverage(complete: bool = True) -> CardCoverage:
    return CardCoverage(
        card_uuid=UUID_Q,
        card_fetched=True,
        history_fetched=True,
        interval_covered=complete,
        description_available=True,
        chat_available=complete,
        header_version_available=True,
        errors=[] if complete else ["chat_unavailable"],
    )


class QuestionSource(FakeSource):
    """Источник с одной карточкой-вопросом и per-card покрытием."""

    def __init__(self, *, complete: bool = True, description: str | None = None):
        super().__init__()
        self.complete = complete
        self.description = description or "Решение: Согласовано покрасить забор."
        self.event = BoardEvent(
            event_id="ev-q1",
            timestamp=msk(2026, 12, 22, 22, 10),
            task_uuid=UUID_Q,
            task_public_id="RNDM-1",
            event_type=EventType.TASK_MOVED,
            previous_column_id=COL_NEW,
            new_column_id=COL_WORK,
            source="synthetic",
        )
        self.card = Task(
            uuid=UUID_Q,
            public_id="RNDM-1",
            title="Синтетический вопрос",
            column_id=COL_WORK,
            description=self.description,
            created_at=msk(2026, 12, 22, 21, 0),
            raw={},
            stickers={},
        )

    def get_board_events(self, board_uuid):
        return Result(items=[self.event], complete=True)

    def read_card(self, uid, **_kwargs):
        assert uid == UUID_Q
        return CardData(
            card_uuid=UUID_Q,
            task=self.card,
            events=[self.event],
            coverage=_coverage(self.complete),
        )


class GoodDigestLLM:
    """Возвращает валидный digest, цитируя все записи из prompt."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, *, system: str, user: str) -> str:
        self.calls += 1
        claims = []
        for block in user.split("\n\n"):
            lines = block.splitlines()
            if not lines:
                continue
            match = re.match(r"\[(.+?)\] kind=(\S+) provenance=", lines[0])
            if not match:
                continue
            quote = "\n".join(lines[1:]).strip()
            claims.append(
                {"record_id": match.group(1), "quote": quote, "kind": "context"}
            )
        return json.dumps(
            {"summary": "Сводка по синтетическому вопросу.", "claims": claims},
            ensure_ascii=False,
        )


class HangingDigestLLM:
    """Висит до отмены; таймаут моделируется timeout=0, без sleep."""

    async def complete_json(self, *, system: str, user: str) -> str:
        await asyncio.Event().wait()
        return "{}"  # pragma: no cover


class BrokenDigestLLM:
    async def complete_json(self, *, system: str, user: str) -> str:
        raise RuntimeError("llm down")


@pytest.mark.asyncio
async def test_rich_protocol_with_digests_and_team_base(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path, source=QuestionSource())
    _set_team_base(p, "https://yougile.com/team/abc123")
    p._digest_llm_override = None
    p._digest_cache_dir = tmp_path / "digest-cache"

    text, meta, payload = await p._build_protocol(msk(2026, 12, 22, 6, 0))
    assert meta["digests"]["count"] >= 1
    assert meta["digests"]["enabled"] is False  # mock-режим: детерминированный fallback
    assert meta["team_base_links"] is True
    assert "https://yougile.com/team/abc123" in payload["strict_text"]
    assert "Согласовано покрасить забор" in text
    assert payload["blocks"]


@pytest.mark.asyncio
async def test_invalid_team_base_not_clickable(tmp_path):
    p, *_ = make_pilot(tmp_path, source=QuestionSource())
    _set_team_base(p, "https://evil.invalid/team/abc")
    p._digest_llm_override = None

    text, meta, payload = await p._build_protocol(msk(2026, 12, 22, 6, 0))
    assert meta["team_base_links"] is False
    assert "evil.invalid" not in text
    assert "evil.invalid" not in payload["strict_text"]


@pytest.mark.asyncio
async def test_llm_digest_used_and_cached(tmp_path):
    llm = GoodDigestLLM()
    p, *_ = make_pilot(tmp_path, source=QuestionSource())
    p._digest_llm_override = llm
    p._digest_cache_dir = tmp_path / "digest-cache"

    text, meta, payload = await p._build_protocol(msk(2026, 12, 22, 6, 0))
    assert meta["digests"]["enabled"] is True
    assert meta["digests"]["count"] >= 1
    assert meta["digests"]["sources"].get("llm") == meta["digests"]["count"]
    assert llm.calls == meta["digests"]["count"]
    assert payload is not None
    assert "Сводка по синтетическому вопросу" in payload["strict_text"]

    # Повторная сборка читает кэш и не дёргает LLM.
    calls_before = llm.calls
    _t2, meta2, _ = await p._build_protocol(msk(2026, 12, 22, 6, 0))
    assert meta2["digests"]["sources"].get("cache") == meta2["digests"]["count"]
    assert llm.calls == calls_before


@pytest.mark.asyncio
async def test_llm_hanging_timeout_zero_falls_back_without_delay(tmp_path):
    p, *_ = make_pilot(
        tmp_path,
        source=QuestionSource(),
        extra_settings={"llm_timeout": 0},
    )
    p._digest_llm_override = HangingDigestLLM()
    p._digest_cache_dir = tmp_path / "digest-cache"

    text, meta, _ = await asyncio.wait_for(
        p._build_protocol(msk(2026, 12, 22, 6, 0)), timeout=2.0
    )
    assert meta["digests"]["count"] >= 1
    assert meta["digests"]["sources"].get("extractive") == meta["digests"]["count"]
    assert "timeout" in meta["digests"]["diagnostics"]
    assert "Согласовано покрасить забор" in text


@pytest.mark.asyncio
async def test_llm_error_does_not_postpone_0600_delivery(tmp_path):
    """LLM падает, но протокол уходит в 06:00 детерминированным fallback."""
    p, repo, api, *_ = make_pilot(tmp_path, source=QuestionSource())
    p._digest_llm_override = BrokenDigestLLM()
    p._digest_cache_dir = tmp_path / "digest-cache"

    await p.tick(msk(2026, 12, 23, 6, 0))
    rich = [c for c in api.calls if c.method == "sendRichMessage"]
    assert len(rich) == 1
    assert rich[0].payload["chat_id"] == CHAT
    assert rich[0].payload["message_thread_id"] == THREAD
    row = p._cycle_row()
    assert row["protocol_state"] == "delivered"
    meta = json.loads(row["protocol_meta"] or "{}")
    assert meta["info"]["digests"]["count"] >= 1
    assert meta["info"]["digests"]["sources"].get("extractive") >= 1


@pytest.mark.asyncio
async def test_coverage_warning_from_read_card_is_truthful(tmp_path):
    p, *_ = make_pilot(tmp_path, source=QuestionSource(complete=False))
    p._digest_llm_override = None
    p._digest_cache_dir = tmp_path / "digest-cache"

    _text, meta, _ = await p._build_protocol(msk(2026, 12, 22, 6, 0))
    assert meta["coverage_warning"]
    assert meta["source_complete"] is False

    p2, *_ = make_pilot(tmp_path / "complete", source=QuestionSource(complete=True))
    _set_team_base(p2, "https://yougile.com/team/abc123")
    p2._digest_llm_override = None
    p2._digest_cache_dir = tmp_path / "digest-cache-2"
    _t, meta2, _ = await p2._build_protocol(msk(2026, 12, 22, 6, 0))
    # Полное покрытие не должно лгать предупреждением об источнике.
    assert meta2["coverage_warning"] is None or "неполн" not in meta2["coverage_warning"].lower()


@pytest.mark.asyncio
async def test_strict_text_fallback_when_rich_unavailable(tmp_path, monkeypatch):
    """Rich отвергнут HTTP 400 (оба рендера) -> strict text sendMessage доставлен."""
    p, repo, api, *_ = make_pilot(tmp_path, source=QuestionSource())
    p._digest_llm_override = None
    p._digest_cache_dir = tmp_path / "digest-cache"

    async def deny_rich(*_args, **_kwargs):
        raise TelegramError(400, "RICH_MESSAGES_NOT_SUPPORTED")

    monkeypatch.setattr(api, "send_rich_message", deny_rich)
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivered"
    sent = api.last(CHAT, method="sendMessage")
    assert sent is not None
    assert "Согласовано покрасить забор" in sent.payload["text"]
    assert api.last(CHAT, method="sendRichMessage") is None


@pytest.mark.asyncio
async def test_backup_hook_fire_and_forget_after_delivery(tmp_path, monkeypatch):
    calls: list[tuple[object, object]] = []

    def fake_schedule(pilot, now):
        calls.append((pilot, now))

        async def boom():
            raise RuntimeError("backup failed")

        return asyncio.create_task(boom())

    import commune_secretary.backup_weekly as backup_weekly

    monkeypatch.setattr(backup_weekly, "schedule_from_pilot", fake_schedule)
    p, repo, api, *_ = make_pilot(tmp_path, source=QuestionSource())
    p._digest_llm_override = None
    p._digest_cache_dir = tmp_path / "digest-cache"

    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivered"
    assert len(calls) == 1 and calls[0][0] is p
    # Ошибка фонового бэкапа не влияет на протокол и на следующий тик.
    await asyncio.sleep(0)
    await p.tick(msk(2026, 12, 23, 6, 1))
    assert len(calls) == 2
    assert len([c for c in api.calls if c.method == "sendRichMessage"]) == 1


@pytest.mark.asyncio
async def test_backup_hook_exception_does_not_block_protocol(tmp_path, monkeypatch):
    def broken_schedule(pilot, now):
        raise RuntimeError("schedule down")

    import commune_secretary.backup_weekly as backup_weekly

    monkeypatch.setattr(backup_weekly, "schedule_from_pilot", broken_schedule)
    p, repo, api, *_ = make_pilot(tmp_path, source=QuestionSource())
    p._digest_llm_override = None
    p._digest_cache_dir = tmp_path / "digest-cache"

    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivered"
    assert len([c for c in api.calls if c.method == "sendRichMessage"]) == 1


def test_mcp_source_real_chat_shape_produces_full_card_coverage():
    """Интеграция MCPSource -> CardData: реальная форма get_task_data.

    Верхнеуровневые ключи taskFullInfo/nextCursor/totalMessages; сообщения
    только внутри taskFullInfo.messages. Карточка должна получить чат
    (chat_available=True) и не иметь chat_unavailable/TASK_HISTORY_INCOMPLETE.
    """
    board_id = "22222222-2222-4222-8222-222222222222"
    project_id = "33333333-3333-4333-8333-333333333333"

    class Transport:
        def post(self, url, payload, headers, timeout):
            method = payload.get("method")
            if method == "initialize":
                return (
                    200,
                    {"result": {"protocolVersion": "2025-06-18"}},
                    {"mcp-session-id": "s1"},
                    "",
                )
            if method == "notifications/initialized":
                return 200, {"result": {}}, {}, ""
            if method == "tools/list":
                tools = [
                    {"name": "get_task_data"},
                    {"name": "get_task_history"},
                ]
                return 200, {"result": {"tools": tools}}, {}, ""
            if method == "tools/call":
                name = payload["params"]["name"]
                args = payload["params"].get("arguments") or {}
                if name == "get_task_data":
                    if args.get("cursor") is None:
                        messages = [
                            {"id": "m2", "text": "Задача 1: сообщение 2"},
                            {"id": "m3", "text": "Задача 1: сообщение 3"},
                        ]
                        nested_cursor = "older"
                    else:
                        messages = [
                            {"id": "m0", "text": "Задача 1: сообщение 0"},
                            {"id": "m1", "text": "Задача 1: сообщение 1"},
                            {"id": "m2", "text": "Задача 1: сообщение 2"},
                        ]
                        nested_cursor = None
                    body = {
                        "taskFullInfo": {
                            "id": UUID_Q,
                            "title": "Задача 1",
                            "description": "<p>Задача 1</p>",
                            "boardId": board_id,
                            "projectId": project_id,
                            "messagesCount": 4,
                            "messages": messages,
                        },
                        "nextCursor": nested_cursor,
                        "totalMessages": 4,
                    }
                elif name == "get_task_history":
                    body = {
                        "events": [],
                        "nextCursor": None,
                        "pageSize": 100,
                        "taskId": UUID_Q,
                    }
                else:
                    raise AssertionError(f"unexpected tool {name}")
                return (
                    200,
                    {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
                    {},
                    "",
                )
            raise AssertionError(f"unexpected method {method}")

    src = MCPSource(
        lambda: "token",
        transport=Transport(),
        retry=RetryPolicy(max_attempts=1, sleep=lambda s: None),
        clock=FakeClock(msk(2026, 12, 22, 21, 0)),
    )
    src.initialize()
    card = src.read_card(
        UUID_Q,
        since=msk(2026, 12, 15, 6, 0),
        until=msk(2026, 12, 23, 6, 0),
        board_uuid=board_id,
        project_uuid=project_id,
    )
    assert card.coverage.card_fetched is True
    assert card.coverage.chat_available is True
    assert card.coverage.history_fetched is True
    assert card.coverage.interval_covered is True
    assert card.coverage.errors == []
    assert [m["id"] for m in card.messages] == ["m0", "m1", "m2", "m3"]
    assert card.task is not None and card.task.title == "Задача 1"


def test_digest_contract_names(tmp_path):
    """Hygiene/контракт: DigestLLMAdapter и DigestCache без сетевых вызовов."""
    adapter = digest_mod.DigestLLMAdapter(object())
    assert hasattr(adapter, "complete_json")
    cache = digest_mod.DigestCache(tmp_path / "c", memory_only=True)
    assert cache.get("missing") is None
