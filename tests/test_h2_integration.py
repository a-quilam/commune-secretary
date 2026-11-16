"""Группа H2: регресс интеграционного ручного теста Telegram (первые реальные прогоны).

h2_start_double — дубль приветствия при /start: контроллер отправлял welcome
сам, затем app._send_screen отправлял тот же экран вторым сообщением.
Остальные — интеграционные проверки сквозного поведения лички.
"""

from __future__ import annotations

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.storage import Repo
from tests.fake_env import FakeApi

CHAT = -1002000
THREAD = 55
USER = 5001


def make_private_app(
    tmp_path, now=None, llm=None, **settings_extra
) -> tuple[App, Repo, FakeClock, FakeApi]:
    from tests.test_f_scenarios import make_app

    app, repo, clock, api = make_app(
        tmp_path, now or msk(2026, 1, 13, 12, 0, 5), llm=llm, admin_user_id=USER
    )
    return app, repo, clock, api


def private_start(user_id: int = USER, message_id: int = 101, update_id: int | None = None) -> dict:
    """Update личного /start от нового пользователя."""
    msg = {
        "message_id": message_id,
        "date": int(msk(2026, 1, 13, 12, 0).timestamp()),
        "text": "/start",
        "from": {"id": user_id, "is_bot": False, "first_name": "Ян", "username": "yan"},
        "chat": {"id": user_id, "type": "private"},
    }
    return {
        "update_id": update_id if update_id is not None else message_id * 10 + 1,
        "message": msg,
    }


async def test_h2_start_single_message(tmp_path):
    """Один /start -> ровно одно отправленное сообщение (дубль приветствия)."""
    app, repo, clock, api = make_private_app(tmp_path)
    upd = private_start()
    await app.handle_update(upd)
    sent = api.messages(USER, "sendMessage")
    assert len(sent) == 1, f"welcome должен уйти ровно один раз, ушло {len(sent)}"
    assert "зарегистрирован" in sent[0].payload["text"]
    # ui_state указывает на это единственное сообщение
    st = repo.get_ui_state(USER)
    assert st["message_id"] == sent[0].result["message_id"]
    assert st["screen"] == {"s": "welcome"}
    # участник зарегистрирован
    assert repo.get_member(USER) is not None


async def test_h2_start_repeated_no_new_message(tmp_path):
    """Повторный /start не шлёт новое сообщение, а редактирует существующий экран."""
    app, repo, clock, api = make_private_app(tmp_path)
    await app.handle_update(private_start())
    first_mid = repo.get_ui_state(USER)["message_id"]

    upd2 = private_start(message_id=102, update_id=1021)
    await app.handle_update(upd2)
    sent = api.messages(USER, "sendMessage")
    assert len(sent) == 1, "повторный /start не должен создавать второе сообщение"
    edits = api.messages(USER, "editMessageText")
    assert edits, "повторный /start должен перерисовать существующий экран"
    assert repo.get_ui_state(USER)["message_id"] == first_mid


# ==== регресс реального бага: опрос затирался welcome при /start ====


async def _setup_collecting(tmp_path, uid=USER, name="Влад"):
    """Приложение в COLLECTING, у uid есть персональный вопрос, опрос доставлен."""
    from commune_secretary.domain import Category
    from tests.fake_env import mk_member

    app, repo, clock, api = make_private_app(tmp_path)
    repo.upsert_member(mk_member(uid, name, "vlad"), clock.now())
    bounds = __import__("commune_secretary.clock", fromlist=["compute_cycle"]).compute_cycle(
        clock.now()
    )
    sess = repo.create_session(
        bounds.start,
        bounds.end,
        __import__("commune_secretary.domain", fromlist=["SessionState"]).SessionState.COLLECTING,
        clock.now(),
    )
    qid = repo.insert_question(
        sess.id,
        1,
        "block:3",
        "1. Домофон. Проверить бота",
        Category.TASK,
        uid,
        name,
    )
    # доставляем опрос (как планировщик)
    from commune_secretary.scheduler import SessionFlow

    flow = SessionFlow(repo, clock, app.llm, api, app.settings)
    from commune_secretary.ui import screens

    screen = screens.main_screen(name, {"total": 1, "done": 0, "open": 1}, session_active=True)
    await flow._deliver_screen(sess, uid, screen)
    poll_mid = repo.poll_delivery(sess.id, uid)["message_id"]
    return app, repo, clock, api, sess, qid, poll_mid


async def test_h2_start_keeps_poll_message(tmp_path):
    """РЕГРЕСС реального бага: /start НЕ заменяет сообщение опроса welcome.

    Реальная БД: poll_delivery mid=11 sent, затем ui_state mid=11 screen=welcome —
    опрос превратился в приветствие. Теперь при активных вопросах /start
    показывает опрос (question_screen), текст сообщения опроса не меняется на welcome.
    """
    app, repo, clock, api, sess, qid, poll_mid = await _setup_collecting(tmp_path)
    poll_text = api.messages(USER, "sendMessage")[0].payload["text"]
    # _setup_collecting доставляет main_screen напрямую (механизм доставки);
    # планировщик при реальном цикле отправляет question_screen (см. P-тесты)
    assert "Секретарь коммуны" in poll_text

    # пользователь жмёт /start в личке (его сообщение)
    await app.handle_update(private_start(message_id=150, update_id=1501))
    # сообщение опроса (poll_mid) НЕ отредактировано в welcome
    poll_edits = [
        c for c in api.messages(USER, "editMessageText") if c.payload["message_id"] == poll_mid
    ]
    for c in poll_edits:
        assert "зарегистрирован" not in c.payload["text"], "опрос не должен превращаться в welcome"
    # ui_state теперь указывает на экран вопроса
    st = repo.get_ui_state(USER)
    assert st["screen"] == {"s": "q", "qid": qid, "ver": repo.get_question(qid).version}, (
        "после /start с активными вопросами — экран вопроса"
    )
    assert st["message_id"] is not None
    # вопрос никуда не делся
    assert repo.get_question(qid).assignee_id == USER
    assert repo.user_queue_visible(USER) if hasattr(repo, "user_queue_visible") else True


async def test_h2_start_with_questions_shows_poll_not_welcome(tmp_path):
    """/start при активных вопросах открывает опрос (question_screen), а не welcome."""
    app, repo, clock, api, sess, qid, poll_mid = await _setup_collecting(tmp_path)
    await app.handle_update(private_start(message_id=150, update_id=1501))
    st = repo.get_ui_state(USER)
    assert st["screen"] == {"s": "q", "qid": qid, "ver": repo.get_question(qid).version}
    # в последнем показанном сообщении нет «зарегистрирован»
    last_send = api.messages(USER, "sendMessage")[-1]
    last_edit = (
        api.messages(USER, "editMessageText")[-1] if api.messages(USER, "editMessageText") else None
    )
    shown = (last_edit or last_send).payload["text"]
    assert "зарегистрирован" not in shown
    assert "Вопрос 1/1" in shown or "Мои вопросы" in shown


async def test_h2_poll_delivery_edit_failure_falls_back(tmp_path):
    """Telegram не дал редактировать старое сообщение -> опрос уходит НОВЫМ
    сообщением, его ID сохраняется в poll_delivery и ui_state."""
    from commune_secretary.tg.api import TelegramError

    app, repo, clock, api, sess, qid, poll_mid = await _setup_collecting(tmp_path)
    # делаем старое сообщение неотредактируемым (удалено в Telegram)
    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    from commune_secretary.ui import screens

    flow = app.flow
    screen = screens.main_screen("Влад", {"total": 1, "done": 1, "open": 0}, session_active=True)
    await flow._deliver_screen(sess, USER, screen)
    row = repo.poll_delivery(sess.id, USER)
    assert row["status"] == "sent", "доставлено новым сообщением"
    new_mids = [c.result["message_id"] for c in api.messages(USER, "sendMessage")]
    assert row["message_id"] in new_mids and row["message_id"] != poll_mid, (
        "ID нового сообщения сохранён"
    )


async def test_h2_retry_poll_does_not_duplicate(tmp_path):
    """Повторная доставка опроса редактирует то же сообщение, а не шлёт новое."""
    app, repo, clock, api, sess, qid, poll_mid = await _setup_collecting(tmp_path)
    before = len(api.messages(USER, "sendMessage"))
    from commune_secretary.ui import screens

    screen = screens.main_screen("Влад", {"total": 1, "done": 0, "open": 1}, session_active=True)
    await app.flow._deliver_screen(sess, USER, screen)
    assert len(api.messages(USER, "sendMessage")) == before, "повтор — edit, без нового сообщения"
    assert repo.poll_delivery(sess.id, USER)["message_id"] == poll_mid


async def test_h2_not_modified_is_success(tmp_path):
    """«message is not modified» при повторной доставке — не failed, attempts не растут."""
    from commune_secretary.tg.api import TelegramError

    app, repo, clock, api, sess, qid, poll_mid = await _setup_collecting(tmp_path)
    api.fail("editMessageText", TelegramError(400, "Bad Request: message is not modified"))
    from commune_secretary.ui import screens

    screen = screens.main_screen("Влад", {"total": 1, "done": 0, "open": 1}, session_active=True)
    await app.flow._deliver_screen(sess, USER, screen)
    row = repo.poll_delivery(sess.id, USER)
    assert row["status"] == "sent"
    assert row["message_id"] == poll_mid


async def test_h2_backlog_starts_processed_no_poll_wipe(tmp_path):
    """Накопленные /start (несколько до доставки опроса) не ломают рассылку.

    Сценарий реального сбоя: бот офлайн, пользователь шлёт /start несколько раз;
    после старта опрос должен доставиться и НЕ быть затёрт отложенным welcome.
    """
    app, repo, clock, api = make_private_app(tmp_path)
    from commune_secretary.domain import Category, SessionState
    from tests.fake_env import mk_member

    repo.upsert_member(mk_member(USER, "Влад", "vlad"), clock.now())
    # накопленные /start подряд (бот "офлайн", затем всё разом)
    await app.handle_update(private_start(message_id=150, update_id=1501))
    await app.handle_update(private_start(message_id=151, update_id=1511))
    # теперь создаём сессию и доставляем опрос
    bounds = __import__("commune_secretary.clock", fromlist=["compute_cycle"]).compute_cycle(
        clock.now()
    )
    sess = repo.create_session(bounds.start, bounds.end, SessionState.COLLECTING, clock.now())
    repo.insert_question(sess.id, 1, "block:3", "1. Домофон", Category.TASK, USER, "Влад")
    from commune_secretary.ui import screens

    screen = screens.main_screen("Влад", {"total": 1, "done": 0, "open": 1}, session_active=True)
    await app.flow._deliver_screen(sess, USER, screen)
    row = repo.poll_delivery(sess.id, USER)
    assert row["status"] == "sent"
    poll_mid = row["message_id"]
    assert poll_mid is not None
    # отложенный welcome НЕ затирает опрос: повторный /start показывает вопрос
    await app.handle_update(private_start(message_id=152, update_id=1521))
    st = repo.get_ui_state(USER)
    assert st["screen"] == {"s": "q", "qid": 1, "ver": 1}, "опрос с вопросами не заменяется welcome"
    # текст poll_mid-сообщения — не welcome
    for c in api.messages(USER, "editMessageText"):
        if c.payload["message_id"] == poll_mid:
            assert "зарегистрирован" not in c.payload["text"]
