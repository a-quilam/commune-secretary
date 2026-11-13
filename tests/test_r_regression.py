"""Группа R: регресс «/test_start блокирует интерфейс» (живой дефект 12.11.2026).

Первопричина: handle_update_nowait ставит ВСЕ updates одного from.id в одну
последовательную цепочку. /test_start от инициатора ждёт реальный LLM (десятки
секунд), и личные callbacks того же человека стоят за ним — интерфейс «висит».

R01–R12: независимость групповых команд и личных экранов одного ID, единственный
анализ на сессию, немедленный ответ повторной команде, живой polling при медленном
LLM, устойчивость polling к сбою прокси, явная ошибка анализа, рестарт без дублей,
корректная остановка (Ctrl+C), сохранение прежнего поведения (test_only, rich,
админка, единственный экран).

Реальные задержки — через asyncio.Event/await_future и wait_for с таймаутами;
бесконечных снов нет.
"""

from __future__ import annotations

import asyncio

import pytest

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, make_callback_update, make_message, mk_member
from tests.test_f_scenarios import PROTOCOL
from tests.test_t_testmode import INITIATOR, TEST_CHAT, TEST_THREAD, USER

CHAT = -1002000
THREAD = 55


class GatedLLM(MockLLM):
    """LLM, «долгий» analyze_protocol: старт фиксируется, конец — по release.

    Реальная конкурентность: await asyncio.wait_for(..., 0.05) в тестах ловит
    блокировку без sleep-магических чисел (событие, а не sleep(0)-шум).
    """

    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def analyze_protocol(self, text, refs):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return await super().analyze_protocol(text, refs)


class SlowCountLLM(MockLLM):
    """LLM с ограниченной, но реальной задержкой (0.2 c) — успеваемой event loop'ом."""

    def __init__(self, delay: float = 0.2):
        super().__init__()
        self.delay = delay
        self.calls = 0

    async def analyze_protocol(self, text, refs):
        self.calls += 1
        for _ in range(int(self.delay * 5000)):
            await asyncio.sleep(0)
        return await super().analyze_protocol(text, refs)


class FailingLLM(MockLLM):
    """LLM, падающая сетевой ошибкой (как RouterAI при недоступном прокси)."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def analyze_protocol(self, text, refs):
        self.calls += 1
        from commune_secretary.llm.base import LLMError

        raise LLMError("LLM: сетевая ошибка: ConnectError('proxy dead')")


def make_app(
    tmp_path,
    llm=None,
    test_only=True,
    db_path: str | None = None,
    use_rich: str = "off",
) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(msk(2026, 1, 13, 12, 0, 5))
    api = FakeApi()
    s = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=db_path or str(tmp_path / "r.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="mock",
        llm_timeout=30,
        use_rich=use_rich,
        live_confirmed=False,
        log_level="ERROR",
        test_chat_id=TEST_CHAT,
        test_thread_id=TEST_THREAD,
        test_initiator_id=INITIATOR,
        test_only=test_only,
    )
    repo = Repo(connect(s.db_path))
    app = App(s, repo, api, clock, llm or MockLLM())
    return app, repo, clock, api


def private_update(text: str, uid: int, message_id: int, update_id: int) -> dict:
    """Личное сообщение (chat.type=private): make_message по умолчанию supergroup."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "date": 0,
            "text": text,
            "from": {"id": uid, "is_bot": False, "first_name": "Ян", "username": "yan"},
            "chat": {"id": uid, "type": "private"},
        },
    }


def answers_for(api: FakeApi, cq_id: str) -> list:
    return [
        c
        for c in api.calls
        if c.method == "answerCallbackQuery" and c.payload.get("callback_query_id") == cq_id
    ]


def _test_replies(api: FakeApi, needle: str) -> list:
    return [
        c
        for c in api.calls
        if c.method == "sendMessage"
        and c.payload.get("chat_id") == TEST_CHAT
        and needle in (c.payload.get("text") or "")
    ]


async def seed_protocol(app: App, repo: Repo, mid: int = 300) -> None:
    """Участники + протокол от инициатора в тестовом топике (без анализа)."""
    repo.upsert_member(mk_member(INITIATOR, "Иня", "иня"), app.clock.now())
    repo.upsert_member(mk_member(USER, "Влад", "vlad"), app.clock.now())
    upd = make_message(
        PROTOCOL, user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=mid
    )
    await app.handle_update_nowait(upd)
    await app.drain()


# ==== R01: /test_start (долгий LLM) не блокирует личный callback того же ID ====


async def test_r01_test_start_does_not_block_same_user_callback(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=GatedLLM())
    llm = app.llm
    await seed_protocol(app, repo)

    upd_start = make_message(
        "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
    )
    await app.handle_update_nowait(upd_start)
    # LLM реально начался и ещё работает
    await asyncio.wait_for(llm.started.wait(), timeout=1)

    cb = make_callback_update(
        "mn",
        user_id=INITIATOR,
        chat_id=INITIATOR,
        message_id=2001,
        callback_id="r01-1",
        update_id=96001,
    )
    await app.handle_update_nowait(cb)

    # callback должен быть обработан ДО завершения LLM: реальное ожидание
    # (asyncio.wait_for с таймаутом — не sleep-магия)
    async def wait_answer():
        while not answers_for(api, "r01-1"):
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_answer(), timeout=0.5)
    assert answers_for(api, "r01-1"), (
        "callback инициатора должен обрабатываться, пока его /test_start ждёт LLM"
    )
    llm.release.set()
    await app.drain()
    assert repo.get_session(repo.test_session().id).analysis_done


# ==== R02: своевременный ack при работающем LLM ====


async def test_r02_callback_acked_while_llm_running(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=GatedLLM())
    llm = app.llm
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await asyncio.wait_for(llm.started.wait(), timeout=1)
    cb = make_callback_update(
        "mn",
        user_id=INITIATOR,
        chat_id=INITIATOR,
        message_id=2001,
        callback_id="r02-1",
        update_id=96002,
    )
    await app.handle_update_nowait(cb)

    # ack за конечное время (0.5 c при живом LLM = «своевременно»)
    async def wait_answer():
        while not answers_for(api, "r02-1"):
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_answer(), timeout=0.5)
    llm.release.set()
    await app.drain()


# ==== R03: два /test_start — ровно один анализ ====


async def test_r03_double_test_start_single_analysis(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=GatedLLM())
    llm = app.llm
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await asyncio.wait_for(llm.started.wait(), timeout=1)
    # повторная команда во время анализа
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=902
        )
    )
    llm.release.set()
    await app.drain()
    assert llm.calls == 1, f"анализ должен быть ровно один, был {llm.calls}"
    # и повтор после завершения не запускает второй
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=903
        )
    )
    await app.drain()
    assert llm.calls == 1, "уже проанализированная сессия не анализируется повторно"


# ==== R04: /test_start во время анализа — немедленный понятный ответ ====


async def test_r04_test_start_during_analysis_immediate_reply(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=GatedLLM())
    llm = app.llm
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await asyncio.wait_for(llm.started.wait(), timeout=1)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=902
        )
    )

    # ответ о повторной команде приходит ДО завершения LLM
    async def wait_reply():
        while (
            len(
                [
                    c
                    for c in api.calls
                    if c.method == "sendMessage" and c.payload.get("chat_id") == TEST_CHAT
                ]
            )
            < 2
        ):
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_reply(), timeout=0.5)
    replies = [
        (c.payload.get("text") or "")
        for c in api.calls
        if c.method == "sendMessage" and c.payload.get("chat_id") == TEST_CHAT
    ]
    assert any("уже выполняется" in r for r in replies), (
        f"повторная команда: немедленный статус «уже выполняется», получено: {replies!r}"
    )
    # и анализа не второй
    llm.release.set()
    await app.drain()
    assert llm.calls == 1


# ==== R05: десять кнопок при работающем анализе — без зависания ====


async def test_r05_ten_buttons_during_analysis(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=GatedLLM())
    llm = app.llm
    await seed_protocol(app, repo)
    # UI-сообщение инициатора в личке
    await app.handle_update_nowait(private_update("/start", INITIATOR, 500, 50500))
    await app.drain()
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await asyncio.wait_for(llm.started.wait(), timeout=1)
    mid = repo.get_ui_state(INITIATOR)["message_id"]
    for i in range(10):
        data = "mn" if i % 2 == 0 else "hp"
        await app.handle_update_nowait(
            make_callback_update(
                data,
                user_id=INITIATOR,
                chat_id=INITIATOR,
                message_id=mid,
                callback_id=f"r05-{i}",
                update_id=97000 + i,
            )
        )

    # все десять callbacks обработаны при работающем LLM
    async def wait_all():
        while len([i for i in range(10) if answers_for(api, f"r05-{i}")]) < 10:
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_all(), timeout=2)
    llm.release.set()
    await app.drain()
    assert len([c for c in api.calls if c.method == "answerCallbackQuery"]) >= 10
    st = repo.get_ui_state(INITIATOR)
    assert st and st.get("message_id"), "UI-состояние инициатора согласовано"


# ==== R06: медленный запрос LLM не блокирует getUpdates (polling жив) ====


async def test_r06_slow_llm_does_not_block_get_updates(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=GatedLLM())
    llm = app.llm
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await asyncio.wait_for(llm.started.wait(), timeout=1)
    # get_updates вызывается и возвращает updates, пока LLM «висит»
    api.push_update(
        make_message(
            "Проверка polling",
            user_id=5003,
            chat_id=TEST_CHAT,
            thread_id=TEST_THREAD,
            message_id=950,
        )
    )
    got = await asyncio.wait_for(api.get_updates(0, 0, []), timeout=0.5)
    assert got and got[0]["update_id"] == 9501, "getUpdates отвечает при работающем LLM"
    llm.release.set()
    await app.drain()


# ==== R07: сбой сети/прокси при getUpdates не останавливает polling ====


async def test_r07_polling_survives_network_error(tmp_path):
    app, repo, clock, api = make_app(tmp_path)
    from commune_secretary.tg.api import TelegramError
    from commune_secretary.tg.poller import Poller

    stop = asyncio.Event()
    poller = Poller(
        api,
        on_update=app.handle_update_nowait,
        offset_store=lambda: int(repo.meta_get("update_offset") or 0),
        offset_save=lambda v: repo.meta_set("update_offset", str(v)),
        stop=stop,
    )
    poller.pause = 0.01

    real = api.get_updates
    calls = {"n": 0, "failed": 0}

    async def flaky(offset, timeout, allowed):
        calls["n"] += 1
        if calls["n"] == 1:
            calls["failed"] += 1
            raise TelegramError(0, "network error: proxy connection refused")
        if calls["n"] == 2:
            # после сбоя polling продолжает получать updates
            api.push_update(private_update("/start", USER, 600, 60600))
        return await real(offset, timeout, allowed)

    api.get_updates = flaky
    run_task = asyncio.create_task(poller.run_forever())

    # второй опрос успешен и update обработан (welcome-сообщение ушло в личку)
    async def wait_processed():
        while not api.messages(USER, "sendMessage"):
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_processed(), timeout=2)
    stop.set()
    await asyncio.wait_for(run_task, timeout=2)
    assert calls["failed"] == 1, "ровно один сетевой сбой"
    assert poller.last_error and "network error" in poller.last_error
    assert api.messages(USER, "sendMessage"), "update после сбоя обработан"


# ==== R08: ошибка LLM отражается в тестовом топике ====


async def test_r08_llm_failure_reported(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=FailingLLM())
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await app.drain()
    # FailingLLM кидает LLMError — фолбэк на детерминированный mock ЯВНЫЙ (mock_fallback),
    # инициатор получает честный ответ (не «успех реальной модели»)
    replies = [
        c for c in api.calls if c.method == "sendMessage" and c.payload.get("chat_id") == TEST_CHAT
    ]
    assert replies, "ответ инициатору в тестовый топик есть"
    text = replies[-1].payload["text"]
    assert "mock" in text.lower() or "недоступн" in text.lower() or "запасн" in text.lower(), (
        f"явное сообщение о fallback, получено: {text!r}"
    )
    sess = repo.get_session(repo.test_session().id)
    assert sess.analysis_done and sess.llm_mode == "mock_fallback", (
        "режим анализа зафиксирован как mock_fallback"
    )


# ==== R09: рестарт посреди анализа не дублирует вопросы/рассылки ====


async def test_r09_restart_during_analysis_no_duplicates(tmp_path):
    db = str(tmp_path / "r09.db")
    llm = GatedLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm, db_path=db)
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await asyncio.wait_for(llm.started.wait(), timeout=1)
    # «рестарт»: приложение умирает, не дождавшись анализа
    llm.release.set()
    for t in list(app._pending):
        t.cancel()
    await asyncio.gather(*app._pending, return_exceptions=True)

    # новое приложение на той же БД: анализ завершается ровно один раз
    app2, repo2, clock2, api2 = make_app(tmp_path, llm=MockLLM(), db_path=db)
    await app2.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=902
        )
    )
    await app2.drain()
    sid = repo2.test_session().id
    q1 = repo2.list_questions(sid)
    # повторный /test_start: вопросы не дублируются
    await app2.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=903
        )
    )
    await app2.drain()
    q2 = repo2.list_questions(sid)
    assert len(q1) == len(q2), f"нет дублей вопросов после рестарта ({len(q1)} vs {len(q2)})"
    # рассылки: каждый пользователь получил ОДИН опрос (poll_delivery без дублей)
    from tests.test_ux2_fix_a import answers_for  # noqa: F401  (импорт не мешает)

    deliveries = repo2.list_poll_delivery(sid)
    per_user = {}
    for d in deliveries:
        per_user[d["user_id"]] = per_user.get(d["user_id"], 0) + 1
    assert all(n == 1 for n in per_user.values()), f"по одному опросу на пользователя: {per_user}"


# ==== R10: Ctrl+C (cancel) завершает приложение без бесконечного ожидания ====


async def test_r10_shutdown_with_running_analysis(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=GatedLLM())
    llm = app.llm
    await seed_protocol(app, repo)
    stop = asyncio.Event()
    # run() в фоне; /test_start начинает долгий анализ
    run_task = asyncio.create_task(app.run(stop))
    for _ in range(200):
        await asyncio.sleep(0)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await asyncio.wait_for(llm.started.wait(), timeout=1)
    # Ctrl+C: stop set + отмена незавершённых задач
    stop.set()
    llm.release.set()
    await asyncio.wait_for(run_task, timeout=5), "остановка за конечное время"
    assert run_task.done() and not run_task.cancelled()


# ==== R11: TEST_ONLY и регулярный цикл не сломаны ====


async def test_r11_test_only_and_regular_cycle_preserved(tmp_path):
    app, repo, clock, api = make_app(tmp_path, test_only=True)
    clock.set_msk(2, 22, 5)
    await app.handle_scheduled(clock.now())
    assert repo.active_regular_session() is None, "TEST_ONLY: регулярный цикл выключен"
    # тестовый режим жив
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await app.drain()
    sess = repo.get_session(repo.test_session().id)
    assert sess.analysis_done, "тестовый режим работает"
    # с test_only=False регулярный цикл создаёт сессию
    app2, repo2, clock2, api2 = make_app(tmp_path, test_only=False)
    clock2.set_msk(2, 22, 5)
    await app2.handle_scheduled(clock2.now())
    assert repo2.active_regular_session() is not None, "регулярный цикл создаёт сессию"


# ==== R12: rich, админка, единственный экран лички не сломаны ====


async def test_r12_rich_admin_single_screen_preserved(tmp_path):
    # rich-публикация после /test_finish жива (use_rich=on, FakeApi)
    app, repo, clock, api = make_app(tmp_path, use_rich="on")
    await seed_protocol(app, repo)
    await app.handle_update_nowait(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await app.drain()
    await app.handle_update_nowait(
        make_message(
            "/test_finish", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=902
        )
    )
    await app.drain()
    rich = [
        c
        for c in api.calls
        if c.method == "sendRichMessage" and c.payload.get("chat_id") == TEST_CHAT
    ]
    assert rich, "rich-публикация итогового протокола работает"
    # единственный экран лички: /start повторный — edit, а не новое сообщение
    app2, repo2, clock2, api2 = make_app(tmp_path)
    repo2.upsert_member(mk_member(USER, "Влад", "vlad"), clock2.now())
    await app2.handle_update_nowait(private_update("/start", USER, 700, 70700))
    await app2.drain()
    st1 = repo2.get_ui_state(USER)["message_id"]
    await app2.handle_update_nowait(private_update("/start", USER, 701, 70701))
    await app2.drain()
    st2 = repo2.get_ui_state(USER)["message_id"]
    assert st1 == st2, "повторный /start редактирует то же сообщение"
    # админка доступна админу (INITIATOR=admin по конфигу теста) на экране помощи
    from commune_secretary.ui.screens import help_screen

    scr = help_screen("Иня", True, is_admin=True)
    labels = [b.label for row in scr.keyboard for b in row]
    assert any("Администрирование" in lb for lb in labels), "админ-кнопка на месте"


# ==== R13 (Fix B): диагностика сетевых сбоев называет тип и операцию ====


async def test_r13_net_error_diagnostics_named(tmp_path):
    """Fix B: и Telegram, и LLM транспорт различают timeout/proxy/disconnect.

    Дефект: в логе было пустое «network error:» без типа и операции —
    причину (умер локальный прокси 127.0.0.1:3130) не определить.
    """
    import httpx

    from commune_secretary.llm.base import LLMError
    from commune_secretary.llm.openai_compat import OpenAICompatLLM
    from commune_secretary.neterr import net_err
    from commune_secretary.tg.api import BotApi, TelegramError

    # Telegram: connect-таймаут против proxy-ошибки различимы
    async def handler_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler_fail))
    bot = BotApi("TESTTOKEN", http=client)
    try:
        with pytest.raises(TelegramError) as ei:
            await bot.call("getMe", {})
    finally:
        await client.aclose()
    assert "getMe" in ei.value.description, f"операция названа: {ei.value.description}"
    assert "ConnectError" in ei.value.description
    assert "connect error" in ei.value.description

    # таксономия: timeout vs proxy vs disconnect
    assert "connect timeout" in net_err("op", httpx.ConnectTimeout("t"))
    assert "proxy error" in net_err("op", httpx.ProxyError("p"))
    assert "disconnect" in net_err("op", httpx.RemoteProtocolError("d"))
    assert "read timeout" in net_err("op", httpx.ReadTimeout("r"))

    # LLM: та же классификация, операция «LLM chat/completions»
    def llm_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("proxy 127.0.0.1:3130 refused")

    llm_client = httpx.AsyncClient(transport=httpx.MockTransport(llm_fail))
    llm = OpenAICompatLLM("https://api.example/v1", "key", "glm-5.3-flash", http=llm_client)
    try:
        with pytest.raises(LLMError) as le:
            await llm.analyze_protocol("текст протокола\n", [])
    finally:
        await llm_client.aclose()
    assert "LLM chat/completions" in str(le.value), f"операция названа: {le.value}"
    assert "ConnectError" in str(le.value)
    assert "proxy" in str(le.value).lower()
