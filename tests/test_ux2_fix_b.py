"""Пакет B (fix): «единственное сообщение в личке».

B01–B10: навигация редактирует единственное экранное сообщение (без дублей),
служебные сообщения пользователя (/start, команды, ввод) удаляются ПОСЛЕ
успешной обработки и только в личке, при технической невозможности edit —
новое сообщение + удаление/разклавиатуривание старого, рестарт не создаёт
второго экрана. Снов на реальное время нет.
"""

from __future__ import annotations

import sqlite3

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
STALE_DELETE = TelegramError(400, "Bad Request: message can't be deleted for everyone")


def make_app(
    tmp_path, llm=None, db_path: str | None = None, **extra
) -> tuple[App, Repo, FakeClock, FakeApi]:
    """App в тестовом режиме (как в пакете A), с управляемыми llm/db_path."""
    clock = FakeClock(msk(2026, 1, 13, 12, 0, 5))
    api = FakeApi()
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=db_path or str(tmp_path / "b.db"),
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
        **extra,
    )
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, llm or MockLLM())
    return app, repo, clock, api


async def start_collecting(app: App, repo: Repo) -> int:
    """Тестовая сессия в COLLECTING: участник + протокол + /test_start.

    /test_start асинхронный (анализ фоновой задачей, пакет R): drain
    дожидается и её — после него вопросы созданы, опросы доставлены.
    """
    repo.upsert_member(mk_member(USER, "Влад", "vlad"), app.clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    return repo.test_session().id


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


def deliver(app: App, upd: dict) -> None:
    """Зарегистрировать update в FakeApi (как getUpdates) и обработать."""
    app.api.push_update(upd)


def bot_screens(api: FakeApi, chat_id: int) -> list[int]:
    """Все живые сообщения бота в чате (sendMessage; edit не создаёт сообщений)."""
    return [c.result["message_id"] for c in api.messages(chat_id, "sendMessage")]


# ==== B01: 20 переходов — sendMessage ровно один (priming), далее edit ====


async def test_b01_navigation_edits_single_message(tmp_path):
    """20 переходов (mn/qs/hp/nme): в личке ровно одно сообщение бота с клавиатурой."""
    app, repo, clock, api = make_app(tmp_path)
    await start_collecting(app, repo)
    mid = repo.get_ui_state(USER)["message_id"]
    assert mid is not None
    # priming: вопрос доставлен sendMessage-ем. Все навигации после него — edit.
    assert len(api.messages(USER, "sendMessage")) == 1

    buttons = ["mn", "qs", "hp", "nme"]
    for i in range(20):
        cb = make_callback_update(
            buttons[i % 4],
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id=f"b01-{i}",
            update_id=98000 + i,
        )
        await app.handle_update(cb)

    assert len(bot_screens(api, USER)) == 1, "навигация не создаёт новых сообщений"
    assert len(api.messages(USER, "editMessageText")) >= 20, "переходы идут через edit"
    final_mid = repo.get_ui_state(USER)["message_id"]
    assert final_mid == mid, "актуальное сообщение не сменилось"
    assert api.screen_markup(USER, final_mid).get("inline_keyboard"), (
        "единственное сообщение бота имеет клавиатуру"
    )


# ==== B02: /start — сообщение пользователя удалено после обработки ====


async def test_b02_start_deletes_user_message(tmp_path):
    """/start в личке: deleteMessage(chat_id, message_id) есть ПОСЛЕ успешной обработки."""
    app, repo, clock, api = make_app(tmp_path)
    upd = private_update("/start", 5001, 4001, 96001)
    deliver(app, upd)
    await app.handle_update(upd)

    assert repo.get_member(5001) is not None, "/start обработан"
    dels = [c for c in api.calls if c.method == "deleteMessage"]
    assert (5001, 4001) in [(c.payload["chat_id"], c.payload["message_id"]) for c in dels], (
        "служебное сообщение пользователя удалено"
    )
    # порядок: удаление после отправки экрана
    send = api.messages(5001, "sendMessage")[0]
    assert api.calls.index(send) < api.calls.index(dels[-1]), "удаление после успешной обработки"


# ==== B03: успешный комментарий — ввод удалён, комментарий сохранён ====


async def test_b03_comment_success_deletes_user_message(tmp_path):
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    await app.handle_update(
        make_callback_update(
            f"q{q.id}:{q.version}:cm",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b03-1",
            update_id=98501,
        )
    )
    tmsg = await api.send_message(USER, "саморезы доехали")
    upd = private_update("саморезы доехали", USER, tmsg["message_id"], 98502)
    deliver(app, upd)
    await app.handle_update(upd)

    assert repo.get_question(q.id).comment == "саморезы доехали", "комментарий сохранён"
    dels = [
        (c.payload["chat_id"], c.payload["message_id"])
        for c in api.calls
        if c.method == "deleteMessage"
    ]
    assert (USER, tmsg["message_id"]) in dels, "ввод пользователя удалён после сохранения"


# ==== B04: сбой сохранения — сообщение пользователя НЕ удалено ====


async def test_b04_save_failure_keeps_user_message(tmp_path):
    """sqlite-ошибка при update_question: keep_user_message, экран «Не получилось сохранить»."""
    from commune_secretary.storage import Repo as _Repo

    class BrokenRepo(_Repo):
        def update_question(self, qid, **fields):
            raise sqlite3.OperationalError("database is locked")

    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    # открываем cm-режим обычным репо, затем подменяем
    await app.handle_update(
        make_callback_update(
            f"q{q.id}:{q.version}:cm",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b04-1",
            update_id=98601,
        )
    )
    assert repo.get_ui_state(USER)["screen"]["s"] == "cm"
    broken = BrokenRepo(repo.conn)
    app.controller.repo = broken
    app.repo = broken

    tmsg = await api.send_message(USER, "защёлка встала")
    upd = private_update("защёлка встала", USER, tmsg["message_id"], 98602)
    deliver(app, upd)
    await app.handle_update(upd)  # не должно бросить

    dels = [
        (c.payload["chat_id"], c.payload["message_id"])
        for c in api.calls
        if c.method == "deleteMessage"
    ]
    assert (USER, tmsg["message_id"]) not in dels, "при сбое сохранения ввод НЕ удалён"
    assert broken.get_question(q.id).comment is None, "ничего не записано"
    # экран показывает «Не получилось сохранить» (alert экрана сбоя) и остаётся
    # в режиме ввода: пользовательский текст не потерян, можно повторить
    res = await broken_repo_result(app, USER)
    assert res.screen.alert is not None and "Не получилось сохранить" in res.screen.alert
    assert res.keep_user_message is True
    final_mid = app.repo.get_ui_state(USER)["message_id"]
    assert "Отправь комментарий" in api.screen_text(USER, final_mid), (
        "режим ввода комментария остался"
    )


async def broken_repo_result(app: App, user_id: int):
    """Повтор ввода на сломанном репо: результат контроллера (TextResult)."""
    return await app.controller.handle_text(user_id, user_id, "защёлка встала", 555)


# ==== B05: сбой edit — новое сообщение, удаление старого / снятие клавиатуры ====


async def test_b05_edit_failure_fallback_delete_old(tmp_path):
    """edit не удался: новое сообщение, ui_state на новом, старое удалено."""
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    await app.handle_update(
        make_callback_update(
            f"q{q.id}:{q.version}:op",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b05-1",
            update_id=98701,
        )
    )
    st = repo.get_ui_state(USER)
    assert st["message_id"] != mid, "ui_state указывает на новое сообщение"
    sends = api.messages(USER, "sendMessage")
    assert sends[-1].result["message_id"] == st["message_id"], "экран доставлен новым сообщением"
    dels = [
        (c.payload["chat_id"], c.payload["message_id"])
        for c in api.calls
        if c.method == "deleteMessage"
    ]
    assert (USER, mid) in dels, "старое сообщение удалено после фолбэка"
    kb_calls = [c for c in api.calls if c.method == "editMessageReplyMarkup"]
    assert not kb_calls, "delete удался — клавиатуру снимать не нужно"


async def test_b05b_edit_and_delete_failure_strips_markup(tmp_path):
    """Второй fail-слой: и edit, и delete не удались — editMessageReplyMarkup вызван."""
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    api.fail(
        "deleteMessage", TelegramError(400, "Bad Request: message can't be deleted for everyone")
    )
    await app.handle_update(
        make_callback_update(
            f"q{q.id}:{q.version}:op",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b05-2",
            update_id=98702,
        )
    )
    st = repo.get_ui_state(USER)
    assert st["message_id"] != mid, "новое сообщение отправлено и записано"
    kb_calls = [c for c in api.calls if c.method == "editMessageReplyMarkup"]
    assert kb_calls, "клавиатура неудалённого старого сообщения снята"
    assert kb_calls[-1].payload["message_id"] == mid
    assert kb_calls[-1].payload["reply_markup"] is None


# ==== B06: неинтерактивность старых сообщений ====


async def test_b06_stale_message_callback_rejected_no_delete_loop(tmp_path):
    """Callback от старого сообщения отклоняется; неудалённое старое не циклит удаление."""
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    # делаем edit невозможным и delete неудаленным (старше 48 ч) -> фолбэк
    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    api.fail("deleteMessage", STALE_DELETE)
    await app.handle_update(
        make_callback_update(
            f"q{q.id}:{q.version}:op",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b06-1",
            update_id=98801,
        )
    )
    api.clear_failures()
    new_mid = repo.get_ui_state(USER)["message_id"]
    assert new_mid != mid, "новое актуальное сообщение записано"
    # ровно одна попытка удаления старого за смену экрана
    old_dels = [
        c for c in api.calls if c.method == "deleteMessage" and c.payload["message_id"] == mid
    ]
    assert len(old_dels) == 1, "ровно одна попытка deleteMessage старого сообщения"

    # старое сообщение (не ui_state.message_id) отклоняется с alert, без мутаций
    stale_cb = make_callback_update(
        f"q{q.id}:{q.version}:st:d",
        user_id=USER,
        chat_id=USER,
        message_id=mid,
        callback_id="b06-2",
        update_id=98802,
    )
    await app.handle_update(stale_cb)
    answers = [
        c
        for c in api.calls
        if c.method == "answerCallbackQuery" and c.payload.get("callback_query_id") == "b06-2"
    ]
    assert answers and answers[-1].payload.get("text") == "⏳ Эти кнопки устарели", (
        "callback от неудалённого старого сообщения отклонён"
    )
    assert repo.get_question(q.id).status is Status.NO_ANSWER, "мутаций нет"


# ==== B07: рестарт не создаёт второе сообщение ====


def carry_over_chats(src: FakeApi, dst: FakeApi) -> None:
    """Перенести известные сообщения/ID между FakeApi (симуляция того, что
    сообщения чата пережили перезапуск бота)."""
    dst._known_message_texts.update(src._known_message_texts)
    dst._known_message_markups.update(src._known_message_markups)
    dst._next_msg_id.update(src._next_msg_id)


async def test_b07_restart_edits_saved_message(tmp_path):
    """Перезапуск App на той же БД + _restore_ui_screens: sendMessage в личку НЕТ."""
    db_path = str(tmp_path / "b07.db")
    app1, repo1, clock1, api1 = make_app(tmp_path, db_path=db_path, admin_user_id=5001)
    upd = private_update("/start", 5001, 4001, 97001)
    deliver(app1, upd)
    await app1.handle_update(upd)
    mid1 = repo1.get_ui_state(5001)["message_id"]
    assert mid1 is not None

    app2, repo2, clock2, api2 = make_app(tmp_path, db_path=db_path, admin_user_id=5001)
    carry_over_chats(api1, api2)  # сообщения чата пережили перезапуск
    await app2._restore_ui_screens()

    assert len(api2.messages(5001, "sendMessage")) == 0, "edit прошёл — новое сообщение не создано"
    assert api2.messages(5001, "editMessageText"), "экран перерисован edit-ом"
    assert repo2.get_ui_state(5001)["message_id"] == mid1, "ID сообщения не изменился"


async def test_b07b_restart_dead_message_replaced_once(tmp_path):
    """Edit не удался при рестарте: новое сообщение записано, старое удалено (1 попытка)."""
    db_path = str(tmp_path / "b07b.db")
    app1, repo1, clock1, api1 = make_app(tmp_path, db_path=db_path, admin_user_id=5001)
    upd = private_update("/start", 5001, 4001, 97001)
    deliver(app1, upd)
    await app1.handle_update(upd)
    mid1 = repo1.get_ui_state(5001)["message_id"]

    app2, repo2, clock2, api2 = make_app(tmp_path, db_path=db_path, admin_user_id=5001)
    carry_over_chats(api1, api2)
    api2.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    await app2._restore_ui_screens()

    st = repo2.get_ui_state(5001)
    assert st["message_id"] != mid1, "новое сообщение записано в ui_state"
    assert len(api2.messages(5001, "sendMessage")) == 1, "ровно один новый экран"
    dels = [
        (c.payload["chat_id"], c.payload["message_id"])
        for c in api2.calls
        if c.method == "deleteMessage"
    ]
    assert (5001, mid1) in dels, "старое сообщение удалено"


# ==== B08: групповые сообщения не удаляются ====


async def test_b08_group_messages_never_deleted(tmp_path):
    """Групповой чат: ни одного deleteMessage с chat_id группы."""
    app, repo, clock, api = make_app(tmp_path)
    repo.upsert_member(mk_member(5001, "Ян", "yan"), clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)

    upd = make_message(
        "Протокол от 6 января", user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=101
    )
    deliver(app, upd)
    await app.handle_update(upd)
    # команда в группе тоже (не личка)
    grp_cmd = make_message("/help", user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=102)
    deliver(app, grp_cmd)
    await app.handle_update(grp_cmd)

    group_dels = [
        c for c in api.calls if c.method == "deleteMessage" and c.payload["chat_id"] == CHAT
    ]
    assert not group_dels, "в групповом чате ничего не удаляется"


# ==== B09: неудалённые старые сообщения — один вызов, экран работает ====


async def test_b09_undelatable_message_single_attempt(tmp_path):
    """48-часовой лимит: старое неудалённое, edit недоступен — фолбэк на новое
    сообщение, попыток delete ровно 1 за смену, дальнейшие переходы работают."""
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    # edit старого невозможен (сообщение «мертво» для Telegram), удалить нельзя (48 ч)
    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    api.fail("deleteMessage", STALE_DELETE)
    await app.handle_update(
        make_callback_update(
            f"q{q.id}:{q.version}:op",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b09-1",
            update_id=98901,
        )
    )
    api.clear_failures()
    new_mid = repo.get_ui_state(USER)["message_id"]
    assert new_mid != mid, "экран применён новым сообщением"
    assert "Вопрос 1" in api.screen_text(USER, new_mid)
    attempts = [
        c for c in api.calls if c.method == "deleteMessage" and c.payload["message_id"] == mid
    ]
    assert len(attempts) == 1, "ровно одна попытка удаления старого, без циклов"
    # дальнейшие переходы работают (уже edit нового сообщения)
    await app.handle_update(
        make_callback_update(
            "qs",
            user_id=USER,
            chat_id=USER,
            message_id=new_mid,
            callback_id="b09-2",
            update_id=98902,
        )
    )
    assert "Мои вопросы" in api.screen_text(USER, repo.get_ui_state(USER)["message_id"])
    assert len(api.messages(USER, "sendMessage")) == 2, "после фолбэка новых сообщений нет"


# ==== B10: быстрые последовательные callback — одна клавиатура ====


async def test_b10_rapid_callbacks_single_screen(tmp_path):
    """Два быстрых callback (nowait+drain): один ui_state, экран = последнее состояние."""
    app, repo, clock, api = make_app(tmp_path)
    sid = await start_collecting(app, repo)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    mid = repo.get_ui_state(USER)["message_id"]

    await app.handle_update_nowait(
        make_callback_update(
            f"q{q.id}:{q.version}:op",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b10-1",
            update_id=99001,
        )
    )
    await app.handle_update_nowait(
        make_callback_update(
            "mn",
            user_id=USER,
            chat_id=USER,
            message_id=mid,
            callback_id="b10-2",
            update_id=99002,
        )
    )
    await app.drain()

    st = repo.get_ui_state(USER)
    assert st["message_id"] == mid, "актуальное сообщение одно"
    assert st["screen"]["s"] == "main", "экран соответствует последнему состоянию"
    assert "Секретарь коммуны" in api.screen_text(USER, mid), "последний экран применён"
    assert len(api.messages(USER, "sendMessage")) == 1, "дублей экранов нет"
