"""Пакет A (fix): неблокирующая обработка updates и устойчивый callback.

A01–A10: одиночный ack на callback, истёкшие/сбойные answerCallbackQuery не роняют
обработку, per-user цепочки задач (последовательно внутри пользователя, параллельно
между пользователями), идемпотентность при «перезапуске» во время обработки,
изоляция сбоя одного пользователя. Снов на реальное время нет: только asyncio.sleep(0).
"""

from __future__ import annotations

import asyncio

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.domain import Status
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from commune_secretary.tg.api import TelegramError
from tests.fake_env import FakeApi, make_callback_update, make_message, mk_member
from tests.test_f_scenarios import PROTOCOL
from tests.test_t_testmode import (
    INITIATOR,
    TEST_CHAT,
    TEST_THREAD,
    USER,
    send_cmd,
    send_test_protocol,
)

CHAT = -1002000
THREAD = 55


def make_app(
    tmp_path, llm=None, db_path: str | None = None
) -> tuple[App, Repo, FakeClock, FakeApi]:
    """App в тестовом режиме (как make_tapp), с управляемыми llm/db_path."""
    clock = FakeClock(msk(2026, 1, 13, 12, 0, 5))
    api = FakeApi()
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=db_path or str(tmp_path / "a.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="mock",
        llm_timeout=30,
        use_rich="off",
        live_confirmed=False,
        log_level="ERROR",
        test_chat_id=TEST_CHAT,
        test_thread_id=TEST_THREAD,
        test_initiator_id=INITIATOR,
    )
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, llm or MockLLM())
    return app, repo, clock, api


async def start_collecting(app: App, repo: Repo) -> int:
    """Тестовая сессия в COLLECTING: участник + протокол + /test_start.

    /test_start асинхронный (анализ фоновой задачей, пакет R): drain
    дожидается и её — после него вопросы созданы, analysis_done=True.
    """
    repo.upsert_member(mk_member(USER, "Влад", "vlad"), app.clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    return repo.test_session().id


def answers_for(api: FakeApi, cq_id: str) -> list:
    return [
        c
        for c in api.calls
        if c.method == "answerCallbackQuery" and c.payload.get("callback_query_id") == cq_id
    ]


def private_update(text: str, uid: int, message_id: int, update_id: int) -> dict:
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


def processed_count(repo: Repo, update_id: int) -> int:
    row = repo.conn.execute(
        "SELECT COUNT(*) AS c FROM processed_updates WHERE update_id=?", (update_id,)
    ).fetchone()
    return row["c"]


class SlowLLM(MockLLM):
    """MockLLM с «долгим» classify_blocks: 2000 уступок управления (без реального сна)."""

    def __init__(self, events: list):
        super().__init__()
        self.events = events

    async def classify_blocks(self, blocks, refs):
        self.events.append("llm:start")
        for _ in range(2000):
            await asyncio.sleep(0)
        self.events.append("llm:end")
        return await super().classify_blocks(blocks, refs)


# ==== A01: ровно один ack на callback ====


async def test_a01_single_ack_per_callback(tmp_path):
    """Даже при медленном контроллере answerCallbackQuery выполняется ровно один раз."""
    app, repo, clock, api = make_app(tmp_path)
    orig = app.controller.handle_callback
    started = []

    async def slow(user_id, chat_id, message_id, data, cq_id=None):
        started.append(user_id)
        for _ in range(1000):
            await asyncio.sleep(0)
        return await orig(user_id, chat_id, message_id, data, cq_id)

    app.controller.handle_callback = slow
    cb = make_callback_update(
        "qs", user_id=5001, chat_id=5001, message_id=2001, callback_id="a01-1", update_id=90001
    )
    await app.handle_update_nowait(cb)
    await app.drain()

    assert started == [5001], "контроллер вызван ровно один раз"
    answers = answers_for(api, "a01-1")
    assert len(answers) == 1, "ровно один answerCallbackQuery на один callback_query.id"


# ==== A02: истёкший callback не роняет обработку ====


async def test_a02_expired_callback_answer_no_crash(tmp_path):
    """Истёкший query при answerCallbackQuery: обработка завершена, мутация применена."""
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]
    attempts = []

    async def expired(cq_id, text=None):
        attempts.append(cq_id)
        raise TelegramError(
            400, "Bad Request: query is too old and response timeout expired or query ID is invalid"
        )

    api.answer_callback_query = expired
    cb = make_callback_update(
        f"q{q.id}:{q.version}:st:d",
        user_id=USER,
        chat_id=USER,
        message_id=mid,
        callback_id="a02-1",
        update_id=92001,
    )
    await app.handle_update(cb)  # не должно бросить

    assert repo.get_question(q.id).status is Status.DONE, "мутация состояния применена"
    assert attempts == ["a02-1"], "answer попытан ровно один раз, без повторов"
    assert processed_count(repo, 92001) == 1, "update не переобрабатывается"


# ==== A03: иная ошибка Telegram при answer также глотается ====


async def test_a03_other_answer_error_swallowed(tmp_path):
    """TelegramError 500 при answerCallbackQuery не выходит из handle_update."""
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    async def broken(cq_id, text=None):
        raise TelegramError(500, "Bad Request: internal server error")

    api.answer_callback_query = broken
    cb = make_callback_update(
        f"q{q.id}:{q.version}:st:d",
        user_id=USER,
        chat_id=USER,
        message_id=mid,
        callback_id="a03-1",
        update_id=93001,
    )
    await app.handle_update(cb)  # не должно бросить

    assert repo.get_question(q.id).status is Status.DONE, "мутация применена несмотря на сбой ack"
    assert processed_count(repo, 93001) == 1


# ==== A04: 20 последовательных нажатий без зависаний ====


async def test_a04_twenty_callbacks_all_answered(tmp_path):
    """Серия навигационных нажатий обрабатывается полностью, финальный экран — последней кнопки."""
    app, repo, clock, api = make_app(tmp_path)
    await start_collecting(app, repo)
    mid = repo.get_ui_state(USER)["message_id"]
    buttons = ["mn", "qs", "hp", "nme"]

    for i in range(20):
        cb = make_callback_update(
            buttons[i % 4],
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id=f"a04-{i}",
            update_id=94000 + i,
        )
        await app.handle_update_nowait(cb)
    await app.drain()

    answered = [
        c
        for c in api.calls
        if c.method == "answerCallbackQuery"
        and str(c.payload.get("callback_query_id", "")).startswith("a04-")
    ]
    assert len(answered) == 20, "каждому нажатию — свой answerCallbackQuery"
    final_mid = repo.get_ui_state(USER)["message_id"]
    assert "Основное имя" in api.screen_text(USER, final_mid), (
        "финальный экран соответствует последней кнопке (nme)"
    )


# ==== A05: повторный /start без дублей ====


async def test_a05_repeated_start_single_member_and_message(tmp_path):
    """Двойной /start: одна запись участника, одно актуальное UI-сообщение."""
    app, repo, clock, api = make_app(tmp_path)
    await app.handle_update(private_update("/start", 5001, 4001, 95001))
    members_after_first = repo.conn.execute("SELECT COUNT(*) AS c FROM members").fetchone()["c"]
    mid1 = repo.get_ui_state(5001)["message_id"]
    assert mid1 is not None, "welcome-экран отправлен"

    await app.handle_update(private_update("/start", 5001, 4002, 95002))
    members_after_second = repo.conn.execute("SELECT COUNT(*) AS c FROM members").fetchone()["c"]
    mid2 = repo.get_ui_state(5001)["message_id"]

    assert members_after_first == members_after_second == 1, "дублей участника нет"
    assert mid2 == mid1, "актуальное сообщение то же (edit), дублей экранов нет"
    ui_rows = repo.conn.execute("SELECT COUNT(*) AS c FROM ui_state WHERE user_id=5001").fetchone()[
        "c"
    ]

    assert ui_rows == 1, "ровно одна запись ui_state"
    sends = [c for c in api.calls if c.method == "sendMessage" and c.payload["chat_id"] == 5001]
    assert len(sends) == 1, "второй /start редактирует, а не шлёт новый экран"


# ==== A06: повторный /test_start не перезапускает анализ ====


async def test_a06_repeated_test_start_single_analysis(tmp_path):
    """/test_start дважды: одна запись analysis_done, второй ответ «уже проанализирована»."""
    app, repo, clock, api = make_app(tmp_path)
    await start_collecting(app, repo)

    reply = await send_cmd(app, "/test_start", mid=902)
    assert "уже проанализирована" in reply.payload["text"], "повтор распознан"
    done_logs = [e for e in repo.last_log(100) if e["kind"] == "analysis_done"]
    assert len(done_logs) == 1, "анализ выполнен ровно один раз"


# ==== A07: /test_start после /test_finish — новая сессия ====


async def test_a07_start_after_finish_new_session(tmp_path):
    """Цикл start -> finish -> start: новый session id, анализ выполнен заново."""
    app, repo, clock, api = make_app(tmp_path)
    sid1 = await start_collecting(app, repo)
    await send_cmd(app, "/test_finish", mid=902)
    assert repo.test_session() is None, "завершённая сессия неактивна"

    await send_test_protocol(app, PROTOCOL, mid=301)
    await send_cmd(app, "/test_start", mid=903)
    await app.drain()
    sid2 = repo.test_session().id
    assert sid2 > sid1, "создана новая тестовая сессия"
    assert repo.get_session(sid2).analysis_done is True, "анализ новой сессии выполнен"
    assert len(repo.list_questions(sid2)) == 5, "вопросы новой сессии созданы"


# ==== A08: долгий LLM не блокирует чужой callback ====


async def test_a08_slow_llm_does_not_block_other_user(tmp_path):
    """Callback другого пользователя выполняется, не дожидаясь LLM-анализа.

    Пакет R: /test_start мгновенно отвечает и запускает анализ фоново —
    LLM работает ПОСЛЕ (или параллельно) чужих callbacks; главное — чужой
    callback не ждёт его завершения.
    """
    events: list[str] = []
    app, repo, clock, api = make_app(tmp_path, llm=SlowLLM(events))
    repo.upsert_member(mk_member(USER, "Влад", "vlad"), clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)  # сессия создана, анализ ещё нет

    orig_cb = app.controller.handle_callback

    async def tracking(user_id, chat_id, message_id, data, cq_id=None):
        events.append("cb:start")
        try:
            return await orig_cb(user_id, chat_id, message_id, data, cq_id)
        finally:
            events.append("cb:end")

    app.controller.handle_callback = tracking

    upd_start = make_message(
        "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
    )
    await app.handle_update_nowait(upd_start)
    cb = make_callback_update(
        "qs", user_id=USER, chat_id=USER, message_id=2001, callback_id="a08-1", update_id=96001
    )
    await app.handle_update_nowait(cb)
    await app.drain()

    assert events.index("cb:end") < events.index("llm:end"), (
        "callback другого пользователя завершился, не дожидаясь LLM"
    )
    assert len(answers_for(api, "a08-1")) == 1, "callback обработан и подтверждён"
    sess = repo.get_session(repo.test_session().id)
    assert sess.analysis_done is True, "анализ после drain завершён"


# ==== A09: «перезапуск» во время обработки без дублей ====


async def test_a09_restart_during_processing_no_duplicates(tmp_path):
    """Второй App на той же БД не обрабатывает ужеclaimed update: вопросы не задублированы."""
    events: list[str] = []
    db_path = str(tmp_path / "a09.db")
    app1, repo1, clock, api1 = make_app(tmp_path, llm=SlowLLM(events), db_path=db_path)
    repo1.upsert_member(mk_member(USER, "Влад", "vlad"), clock.now())
    await send_test_protocol(app1, PROTOCOL, mid=300)

    upd = make_message(
        "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
    )
    await app1.handle_update_nowait(upd)  # НЕ drain
    await asyncio.sleep(0)  # первый App успел claim и ушёл в долгий LLM

    settings = app1.settings
    repo2 = Repo(connect(settings.db_path))
    app2 = App(settings, repo2, FakeApi(), clock, MockLLM())
    await app2.handle_update(upd)  # тот же update_id: claim_update не пустит
    await app1.drain()

    sid = repo1.test_session().id
    qs1 = repo1.list_questions(sid)
    qs2 = repo2.list_questions(sid)
    assert len(qs1) == len(qs2) == 5, "вопросы не задублированы"
    assert len({q.local_no for q in qs1}) == 5, "local_no уникальны"
    assert processed_count(repo2, upd["update_id"]) == 1, "update заявлен ровно один раз"


# ==== A10: сбой callback одного пользователя не мешает другому ====


async def test_a10_user_failure_isolated(tmp_path):
    """RuntimeError в контроллере для uid1: uid2 обработан, зацикливания нет."""
    app, repo, clock, api = make_app(tmp_path)
    repo.upsert_member(mk_member(5001, "Ян", "yan"), clock.now())
    repo.upsert_member(mk_member(5002, "Влад", "vlad"), clock.now())
    orig = app.controller.handle_callback
    seen: list[int] = []

    async def flaky(user_id, chat_id, message_id, data, cq_id=None):
        seen.append(user_id)
        if user_id == 5001:
            raise RuntimeError("boom-5001")
        return await orig(user_id, chat_id, message_id, data, cq_id)

    app.controller.handle_callback = flaky

    upd1 = make_callback_update(
        "qs", user_id=5001, chat_id=5001, message_id=2001, callback_id="a10-1", update_id=97001
    )
    await app.handle_update(upd1)  # исключение глотается, не выходит наружу
    upd2 = make_callback_update(
        "qs", user_id=5002, chat_id=5002, message_id=2002, callback_id="a10-2", update_id=97002
    )
    await app.handle_update(upd2)

    assert seen == [5001, 5002], "каждый update обработан ровно один раз, без циклов"
    assert len(answers_for(api, "a10-2")) == 1, "callback второго пользователя обработан"
    assert processed_count(repo, 97001) == 1, "update первого не переобрабатывается бесконечно"
    assert processed_count(repo, 97002) == 1
