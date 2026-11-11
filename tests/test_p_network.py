"""Группа P: сеть и конфигурация запуска (HTTPS_PROXY, LLM-режим).

Правило: сеть только в tg/api.py и llm/openai_compat.py. Оба модуля создают
httpx.AsyncClient с trust_env=True (по умолчанию) — HTTPS_PROXY/HTTP_PROXY из
окружения (systemd EnvironmentFile=.env) применяются к Telegram и RouterAI.
Тесты проверяют это БЕЗ сети: перехватом TCP-подключений и фактов конфигурации.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket

import httpx
import pytest

from commune_secretary.config import Settings
from commune_secretary.llm.openai_compat import OpenAICompatLLM
from commune_secretary.tg.api import BotApi


@pytest.fixture()
def proxy_env(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3130")
    monkeypatch.setenv("NO_PROXY", "")
    return "http://127.0.0.1:3130"


def _tcp_targets(fn, host: str) -> list[tuple]:
    """TCP-адреса, к которым физически подключился socket во время fn()."""
    connected: list[tuple] = []
    orig = socket.socket.connect

    def spy(self, address):
        connected.append(address)
        return orig(self, address)

    socket.socket.connect = spy
    try:
        fn()
    finally:
        socket.socket.connect = orig
    return [a for a in connected if isinstance(a, tuple) and len(a) == 2]


def test_p1_botapi_traffic_goes_through_proxy(proxy_env):
    """HTTPS_PROXY: запросы Telegram физически идут через прокси-хост."""
    api = BotApi("123456:AAfake")

    async def run():
        cl = await api._client()
        try:
            # прокси в песочнице может не слушать: важен факт ПОДКЛЮЧЕНИЯ, не ответ
            with contextlib.suppress(Exception):
                await asyncio.wait_for(cl.post("https://api.telegram.org/bot1/x", json={}), 3)
        finally:
            await api.aclose()

    targets = _tcp_targets(lambda: asyncio.run(run()), "127.0.0.1")
    proxy_hits = [a for a in targets if a[1] == 3130]
    assert proxy_hits, f"подключения должны идти на прокси 127.0.0.1:3130, были: {targets}"
    # и НЕ напрямую к Telegram
    assert not any("telegram" in str(a) for a in targets)


def test_p2_llm_client_traffic_goes_through_proxy(proxy_env):
    """HTTPS_PROXY: собственный клиент OpenAICompatLLM тоже идёт через прокси."""
    llm = OpenAICompatLLM("https://routerai.ru/api/v1", "k", "m", timeout=3)

    async def run():
        cl = await llm._client()
        try:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    cl.post("https://routerai.ru/api/v1/chat/completions", json={}), 3
                )
        finally:
            await llm._http.aclose()

    targets = _tcp_targets(lambda: asyncio.run(run()), "127.0.0.1")
    assert any(a[1] == 3130 for a in targets), f"LLM должен идти через прокси, были: {targets}"


def test_p3_botapi_trust_env_not_disabled():
    """BotApi не отключает trust_env (иначе прокси из .env молча игнорировался бы)."""
    import inspect

    src = inspect.getsource(BotApi)
    assert "trust_env=False" not in src, " BotApi не должен глушить env-прокси"


def test_p4_llm_reuses_single_client(proxy_env):
    """Собственный клиент LLM создаётся один раз (не на каждый запрос)."""
    llm = OpenAICompatLLM("https://routerai.ru/api/v1", "k", "m", timeout=3)
    c1 = asyncio.run(llm._client())
    c2 = asyncio.run(llm._client())
    assert c1 is c2


def test_p5_llm_injected_client_wins(proxy_env):
    """Инжектированный клиент (тесты MockTransport) не заменяется env-прокси."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"items": []}'}}]})

    llm = OpenAICompatLLM(
        "https://routerai.ru/api/v1",
        "k",
        "m",
        timeout=3,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    from commune_secretary.llm.base import Block

    res = asyncio.run(llm.classify_blocks([Block(index=0, text="x")], []))
    assert len(res.items) == 0
    assert calls and "chat/completions" in calls[0]


def test_p6_settings_test_mode_requires_all():
    """Тестовый режим включён только при всех трёх переменных."""
    base = dict(
        bot_token=None,
        target_chat_id=-1,
        target_thread_id=1,
        db_path=":memory:",
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="m",
        llm_timeout=1,
        use_rich="off",
        live_confirmed=False,
        log_level="ERROR",
    )
    assert not Settings(**base).test_mode_enabled
    assert not Settings(**base, test_chat_id=-100).test_mode_enabled
    assert not Settings(**base, test_chat_id=-100, test_thread_id=7).test_mode_enabled
    s = Settings(**base, test_chat_id=-100, test_thread_id=7, test_initiator_id=42)
    assert s.test_mode_enabled
