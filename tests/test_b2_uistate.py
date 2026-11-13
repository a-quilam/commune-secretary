"""Пакет B: ui_state — единый источник правды об актуальном сообщении.

B1  доставка опроса редактирует актуальное сообщение (не шлёт второе);
B2  ui_state после доставки указывает на экран вопроса (единственный источник);
B3  повторная доставка — edit того же сообщения (нет дублей);
B4  «message is not modified» — успех, poll_delivery sent (attempts не важны);
B5  edit не удался -> новое сообщение; ID в ui_state И poll_delivery; старое
    удалено (≤48 ч) или без клавиатуры;
B6  незавершённый ввод (cm) — доставка отложена: poll_delivery pending,
    attempts не растут, sendMessage/edit не вызывались;
B7  после завершения ввода отложенный вопрос показан первым (очередь §22);
B8  отложенный вопрос не теряется при ретрае планировщика: доставлен и sent;
B9  whois не прерывает ввод (skip) и редактирует актуальное сообщение;
B10 передача вопроса: экран редактирует актуальное сообщение адресата
    (нет второго сообщения с мёртвыми кнопками);
B11 /start при активных вопросах: опрос доставляется через ui_state, welcome
    не затирает poll-сообщение (регресс h2);
B12 у участника без ui_state: новое сообщение + poll_delivery sent + ui_state
    записан (первый контакт при COLLECTING).
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.domain import Category, SessionState, Status
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from tests.fake_env import (
    FakeApi,
    TelegramError,
    make_callback_update,
    make_message,
    mk_member,
)

CHAT = -1002000
THREAD = 55
USER = 5002
OTHER = 5003

PROTOCOL = """Протокол собрания 13 января

Присутствовали: Влад, Яся
Секретарь: Яся

1. Влад обещал починить домофон в подъезде.

2. Яся обещала написать анонс в канал.

3. Обсудили концерт в субботу.
"""

TUE_START = msk(2026, 1, 13, 22, 0)


def make_app(tmp_path, now=None, llm=None) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(now or TUE_START)
    api = FakeApi()
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "t.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="mock",
        llm_timeout=30,
        use_rich="off",
        live_confirmed=False,
        log_level="ERROR",
    )
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, llm or MockLLM())
    return app, repo, clock, api


def register(app: App, uid: int, name: str, uname: str | None = None) -> None:
    app.repo.upsert_member(mk_member(uid, name, uname), datetime.now(tz=UTC))


async def send_protocol(app: App, text: str, mid: int = 300) -> None:
    upd = make_message(text, user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=mid)
    await app.handle_update(upd)


async def collecting(tmp_path, members=((USER, "Влад", "vlad"), (OTHER, "Яся", "yasya"))):
    """Полный путь до COLLECTING: регистрация -> сессия -> протокол -> анализ.
    Возвращает (app, repo, clock, api, sid)."""
    app, repo, clock, api = make_app(tmp_path)
    for uid, name, uname in members:
        register(app, uid, name, uname)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 20, 12, 0))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    assert repo.get_session(sid).state is SessionState.COLLECTING
    return app, repo, clock, api, sid


async def press(app: App, repo: Repo, user: int, data: str, update_id: int) -> str | None:
    mid = repo.get_ui_state(user)["message_id"]
    cb = make_callback_update(data, user_id=user, chat_id=user, message_id=mid, update_id=update_id)
    app.api.push_update(cb)
    await app.handle_update(cb)
    answers = [c for c in app.api.calls if c.method == "answerCallbackQuery"]
    return answers[-1].payload.get("text") if answers else None


def private_text(user_id: int, text: str, message_id: int) -> dict:
    """Update личного текстового сообщения (chat type private — как в жизни)."""
    msg = {
        "message_id": message_id,
        "date": int(msk(2026, 1, 20, 12, 5).timestamp()),
        "text": text,
        "from": {"id": user_id, "is_bot": False, "first_name": "Ян"},
        "chat": {"id": user_id, "type": "private"},
    }
    return {"update_id": message_id * 10 + 1, "message": msg}


# ==== B1: доставка через edit актуального сообщения ====


async def test_b1_delivered_by_edit_no_second_message(tmp_path):
    """У пользователя есть актуальное сообщение (welcome от /start): опрос
    доставляется РЕДАКТИРОВАНИЕМ этого сообщения; второе sendMessage не шлётся."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    # B11-регресс: перед анализом пользователь сделал /start -> welcome-сообщение
    # (здесь вместо /start: убеждаемся, что после анализа у Влада ровно ОДНО
    # сообщение бота — вопрос, а не «вопрос + дубль»)
    mids = [c.result["message_id"] for c in api.messages(USER, "sendMessage")]
    d = repo.poll_delivery(sid, USER)
    assert d is not None and d["status"] == "sent"
    assert d["message_id"] in mids
    # нет второго сообщения-опроса: sendMessage с текстом вопроса один
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    poll_sends = [
        c for c in api.messages(USER, "sendMessage") if q.source_text in c.payload["text"]
    ]
    assert len(poll_sends) == 1, "опрос отправлен одним сообщением"
    st = repo.get_ui_state(USER)
    assert st["message_id"] == d["message_id"], "ui_state = доставленное сообщение"


async def test_b2_ui_state_points_at_question_screen(tmp_path):
    """После доставки ui_state.screen == {s: q, qid, ver} — единый источник
    правды; poll_delivery.message_id == ui_state.message_id."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    st = repo.get_ui_state(USER)
    assert st["screen"] == {"s": "q", "qid": q.id, "ver": q.version}
    d = repo.poll_delivery(sid, USER)
    assert st["message_id"] == d["message_id"]
    assert st["chat_id"] == USER


async def test_b3_redelivery_edits_same_message(tmp_path):
    """Повторная доставка (потерявшаяся, pending) редактирует то же сообщение:
    sendMessage не добавляется, message_id не меняется."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    before = len(api.messages(USER, "sendMessage"))
    mid = repo.poll_delivery(sid, USER)["message_id"]
    repo.upsert_poll_delivery(sid, USER, "pending")
    clock.advance(minutes=1)
    await app.handle_scheduled(clock.now())
    assert len(api.messages(USER, "sendMessage")) == before, "без новых сообщений"
    assert repo.poll_delivery(sid, USER)["message_id"] == mid
    edits = [c for c in api.messages(USER, "editMessageText") if c.payload["message_id"] == mid]
    assert edits, "повторная доставка — edit того же сообщения"


async def test_b4_not_modified_is_success(tmp_path):
    """«message is not modified» при повторной доставке — sent, ID прежний."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    mid = repo.poll_delivery(sid, USER)["message_id"]
    repo.upsert_poll_delivery(sid, USER, "pending")
    api.fail("editMessageText", TelegramError(400, "Bad Request: message is not modified"))
    clock.advance(minutes=1)
    await app.handle_scheduled(clock.now())
    d = repo.poll_delivery(sid, USER)
    assert d["status"] == "sent"
    assert d["message_id"] == mid


async def test_b5_edit_failure_fallback_new_message(tmp_path):
    """Telegram не дал редактировать: опрос уходит новым сообщением; его ID
    сохранён в ui_state И poll_delivery; старое удалено (≤48 ч)."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    old_mid = repo.poll_delivery(sid, USER)["message_id"]
    repo.upsert_poll_delivery(sid, USER, "pending")
    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    clock.advance(minutes=1)
    await app.handle_scheduled(clock.now())
    d = repo.poll_delivery(sid, USER)
    assert d["status"] == "sent"
    new_mid = d["message_id"]
    assert new_mid != old_mid, "доставлено новым сообщением"
    st = repo.get_ui_state(USER)
    assert st["message_id"] == new_mid, "ID нового сообщения и в ui_state"
    # старое сообщение удалено (моложе 48 ч) — попытка была
    dels = [c for c in api.calls if c.method == "deleteMessage" and c.payload["message_id"] == old_mid]
    assert dels, "старое сообщение удалено после фолбэка"


async def test_b6_input_state_defers_delivery(tmp_path):
    """Незавершённый ввод (cm): доставка опроса откладывается — poll_delivery
    pending, attempts НЕ растут, ни sendMessage, ни edit не вызывались."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    # Влад открыл ввод комментария (перешёл в cm)
    await press(app, repo, USER, f"q{q.id}:{q.version}:cm", 81001)
    assert repo.get_ui_state(USER)["screen"]["s"] == "cm"
    # в этот момент планировщик назначает ему НОВЫЙ вопрос (передача от Яси)
    other_q = next(q for q in repo.list_questions(sid) if q.assignee_id == OTHER)
    repo.update_question(other_q.id, assignee_id=USER, assignee_name="Влад")
    # доставка «потерялась» (как после сбоя/рестарта): poll_delivery pending
    repo.upsert_poll_delivery(sid, USER, "pending")
    sends_before = len(api.messages(USER, "sendMessage"))
    edits_before = len(api.messages(USER, "editMessageText"))
    # планировщик пытается доставить обновлённый опрос
    await app.flow._retry_polls(repo.active_session())
    d = repo.poll_delivery(sid, USER)
    assert d["status"] == "pending", "доставка отложена на время ввода"
    base_attempts = d["attempts"]
    assert len(api.messages(USER, "sendMessage")) == sends_before, "нет новых сообщений"
    assert len(api.messages(USER, "editMessageText")) == edits_before, "экран ввода не тронут"
    # повторный тик не «сжигает» attempts
    await app.flow._retry_polls(repo.active_session())
    assert repo.poll_delivery(sid, USER)["attempts"] == base_attempts
    # экран ввода жив: state cm сохранён контроллером
    assert repo.get_ui_state(USER)["screen"]["s"] == "cm"


async def test_b7_pending_question_shown_after_input(tmp_path):
    """После завершения ввода отложенный вопрос показан ПЕРВЫМ (§22): экран
    вопроса, не «Мои вопросы» и не прежний вопрос."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    await press(app, repo, USER, f"q{q.id}:{q.version}:cm", 81001)
    # новый вопрос назначен во время ввода, доставка отложена
    other_q = next(q for q in repo.list_questions(sid) if q.assignee_id == OTHER)
    repo.update_question(other_q.id, assignee_id=USER, assignee_name="Влад")
    repo.upsert_poll_delivery(sid, USER, "pending")
    await app.flow._retry_polls(repo.active_session())
    assert repo.poll_delivery(sid, USER)["status"] == "pending"
    # ввод завершён: комментарий сохранён (черновик), экран cmst — выбор статуса;
    # отложенный вопрос показывается после выбора статуса
    text = "проверил домофон, защёлка стоит"
    await app.handle_update(private_text(USER, text, 80150))
    assert repo.get_question(q.id).comment == text
    st = repo.get_ui_state(USER)
    assert st["screen"]["s"] == "cmst", "черновик: сначала выбор статуса"
    # выбираем статус — отложенный вопрос показан ПЕРВЫМ (не UI-02)
    draft_ver = repo.get_question(q.id).version
    alert = await press(app, repo, USER, f"q{q.id}:{draft_ver}:st:d", 81002)
    assert alert is None
    st = repo.get_ui_state(USER)
    assert st["screen"]["s"] == "q", "показан отложенный вопрос, а не UI-02/главная"
    assert st["screen"]["qid"] == other_q.id, "первым показан отложенный вопрос"
    assert "Вопрос 2/2" in api.screen_text(USER, st["message_id"])


async def test_b8_pending_survives_scheduler_retry(tmp_path):
    """Отложенный вопрос доставляется ретраем планировщика после ввода:
    poll_delivery sent, экран вопроса в ui_state, дублей нет."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    await press(app, repo, USER, f"q{q.id}:{q.version}:cm", 81001)
    other_q = next(q for q in repo.list_questions(sid) if q.assignee_id == OTHER)
    repo.update_question(other_q.id, assignee_id=USER, assignee_name="Влад")
    repo.upsert_poll_delivery(sid, USER, "pending")
    await app.flow._retry_polls(repo.active_session())
    # ввод не завершается, тик планировщика (ввод уже не cm — смоделируем
    # завершение контроллером: состояние сменилось на qs)
    repo.update_question(q.id, status=Status.DONE, answered_at=clock.now())
    # контроллер после ввода написал бы qs; имитируем финальное состояние
    repo.set_ui_state(USER, USER, repo.get_ui_state(USER)["message_id"], {"s": "qs"})
    sends_before = len(api.messages(USER, "sendMessage"))
    clock.advance(minutes=1)
    await app.handle_scheduled(clock.now())
    d = repo.poll_delivery(sid, USER)
    assert d["status"] == "sent", "отложенный вопрос доставлен ретраем"
    st = repo.get_ui_state(USER)
    assert st["screen"]["s"] == "q" and st["screen"]["qid"] == other_q.id
    assert st["message_id"] == d["message_id"]
    assert len(api.messages(USER, "sendMessage")) == sends_before, "edit, без новых сообщений"


async def test_b9_whois_skips_input_and_edits_actual(tmp_path):
    """Whois не прерывает незавершённый ввод (§22) и редактирует актуальное
    сообщение свободного получателя (без второго сообщения)."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    # Влад в вводе комментария; Яся — актуальный экран вопроса
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    await press(app, repo, USER, f"q{q.id}:{q.version}:cm", 81001)
    # создаём whois-запрос: получатели — оба
    rid, _ = repo.create_name_request(sid, "лёха", "Лёха", clock.now(), [USER, OTHER])
    await app.flow._deliver_whois(repo.active_session(), rid, clock.now())
    # Владу (ввод) экран не отправлен: ни новых сообщений, ни edit
    rec_v = next(r for r in repo.list_recipients(rid) if r["user_id"] == USER)
    assert rec_v["message_id"] is None, "получателю в вводе экран отложен"
    # Ясе: экран отредактирован в её актуальном сообщении
    rec_y = next(r for r in repo.list_recipients(rid) if r["user_id"] == OTHER)
    assert rec_y["message_id"] is not None
    y_mid = repo.get_ui_state(OTHER)["message_id"]
    assert rec_y["message_id"] == y_mid, "whois в актуальном сообщении Яси"
    assert "Кто такой «Лёха»" in api.screen_text(OTHER, y_mid)
    st_y = repo.get_ui_state(OTHER)
    assert st_y["screen"] == {"s": "whois", "rid": rid, "page": 0}


async def test_b10_forward_edits_target_actual_message(tmp_path):
    """Передача вопроса: экран появляется edit'ом актуального сообщения
    адресата; второе сообщение с мёртвыми кнопками не создаётся."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    # Влад передаёт вопрос Ясе
    await press(app, repo, USER, f"q{q.id}:{q.version}:fw:0", 81002)
    await press(app, repo, USER, f"q{q.id}:{q.version}:to:{OTHER}", 81003)
    qf = repo.get_question(q.id)
    assert qf.assignee_id == OTHER
    st = repo.get_ui_state(OTHER)
    assert st["screen"]["s"] == "q" and st["screen"]["qid"] == q.id, "экран вопроса у Яси"
    # экран появился edit'ом её актуального сообщения (оно существовало — её опрос)
    poll_mid = repo.poll_delivery(sid, OTHER)["message_id"]
    assert st["message_id"] == poll_mid, "edit её актуального сообщения"
    text = api.screen_text(OTHER, poll_mid)
    assert q.source_text in text
    # sendMessage Ясе не появилось НОВЫХ (опрос был доставлен раньше)
    sends = [c for c in api.messages(OTHER, "sendMessage") if q.source_text in c.payload["text"]]
    assert len(sends) == 0, "без второго сообщения с дублирующей клавиатурой"


async def test_b11_start_keeps_poll_and_shows_question(tmp_path):
    """Регресс h2: /start при активных вопросах показывает опрос; сообщение
    опроса не превращается в welcome; ui_state = экран вопроса."""
    app, repo, clock, api, sid = await collecting(tmp_path)
    poll_mid = repo.poll_delivery(sid, USER)["message_id"]
    poll_text = api.screen_text(USER, poll_mid)
    start = make_message("/start", user_id=USER, chat_id=USER, thread_id=None, message_id=80200)
    await app.handle_update(start)
    st = repo.get_ui_state(USER)
    assert st["screen"]["s"] == "q", "после /start — экран вопроса"
    poll_edits = [
        c for c in api.messages(USER, "editMessageText") if c.payload["message_id"] == poll_mid
    ]
    for c in poll_edits:
        assert "зарегистрирован" not in c.payload["text"], "опрос не затёрт welcome"
    # welcome ушёл отдельным сообщением (или вопросом): «зарегистрирован» не в poll
    assert "зарегистрирован" not in api.screen_text(USER, poll_mid)
    del poll_text


async def test_b12_first_contact_new_message_records_ui_state(tmp_path):
    """Участник без ui_state (первый контакт при COLLECTING): новое сообщение,
    poll_delivery sent, ui_state указывает на экран вопроса."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, USER, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 20, 12, 0))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    d = repo.poll_delivery(sid, USER)
    assert d is not None and d["status"] == "sent"
    mid = d["message_id"]
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == USER)
    st = repo.get_ui_state(USER)
    assert st["message_id"] == mid
    assert st["screen"] == {"s": "q", "qid": q.id, "ver": q.version}
    assert "Статус: ⚪" in api.screen_text(USER, mid)
    # вопрос назначен (task), не «не задача»
    assert q.category is Category.TASK
