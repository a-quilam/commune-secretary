"""Обязательные сквозные сценарии UX v2 (§49–54, E2E-01…E2E-06).

Каждый сценарий — это полный жизненный цикл через App (как настоящий Telegram):
FakeApi + FakeClock + MockLLM + SQLite, без сети. Каждый шаг проверяется через
FakeApi (журнал вызовов) и SQLite (questions/ui_state/name_requests/outbox).
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

from commune_secretary.app import App
from commune_secretary.clock import msk
from commune_secretary.config import Settings
from commune_secretary.domain import (
    Category,
    MembershipState,
    RequestState,
    SessionState,
    Status,
    encode_admin,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.renderer import _short_heading, build_final_document, preserve_check
from commune_secretary.storage import Repo, connect
from commune_secretary.tg.rich_adapter import flat_text_of
from tests.fake_env import FakeApi, FakeClock, make_callback_update, make_message, mk_member

CHAT = -1002000
THREAD = 55

# Тестовый режим (§53): отдельный чат/топик/инициатор
TEST_CHAT = -1009999
TEST_THREAD = 77
INITIATOR = 999

# Три задачи (Влад/Яся/не назначен), одно обсуждение (концерт), одно решение (лампа),
# многострочный пункт 5 — задача Яси.
PROTOCOL = """Протокол собрания 13 января

Присутствовали: Влад, Яся, Марк
Секретарь: Марк

1. Влад обещал починить домофон в подъезде.

2. Обсудили, как прошёл концерт в субботу.

3. Надо решить, покупать ли новую лампу в общую комнату.

4. Лёха напишет анонс в канал.

5. Яся должна согласовать расписание дежурств на месяц
   и пришлёт его в чат до конца недели.
"""

PROTOCOL_NO_LEKHA = """Протокол собрания 13 января

Присутствовали: Влад, Яся, Марк
Секретарь: Марк

1. Влад обещал починить домофон в подъезде.

2. Обсудили, как прошёл концерт в субботу.

3. Надо решить, покупать ли новую лампу в общую комнату.

4. Яся напишет анонс в канал.

5. Яся должна согласовать расписание дежурств на месяц
   и пришлёт его в чат до конца недели.
"""

# ==== E2E-01 — обычный коммунар (§49) ====
# Три задачи Владу (шаги 2–8 ТЗ), одно обсуждение, одно решение.
# Whois-сценарий («Лёха») — отдельный E2E-03 (§51).
PROTOCOL_49 = """Протокол собрания 13 января

Присутствовали: Влад, Яся, Марк
Секретарь: Марк

1. Влад обещал починить домофон в подъезде.

2. Влад должен согласовать расписание дежурств на месяц
   и пришлёт его в чат до конца недели.

3. Влад поможет купить новую лампу в общую комнату.

4. Обсудили, как прошёл концерт в субботу.

5. Надо решить, покупать ли новую лампу в общую комнату.
"""

TUE_START = msk(2026, 1, 13, 22, 0)  # старт цикла вт 22:00
ANALYSIS = msk(2026, 1, 20, 12, 0)  # вт 12:00
DEADLINE = msk(2026, 1, 20, 21, 30)  # вт 21:30


def make_app(tmp_path, now=None, llm=None, **extra):
    clock = FakeClock(now or TUE_START)
    api = FakeApi()
    base = dict(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "e2e.db"),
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
    base.update(extra)
    settings = Settings(**base)
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, llm or MockLLM())
    return app, repo, clock, api


def register(app, uid, name, uname=None):
    app.repo.upsert_member(mk_member(uid, name, uname), datetime.now(tz=UTC))


async def send_protocol(app, text, mid=300, uid=5002):
    upd = make_message(text, user_id=uid, chat_id=CHAT, thread_id=THREAD, message_id=mid)
    await app.handle_update(upd)


async def press(app, repo, user, data, update_id):
    """Нажать кнопку от имени пользователя на его актуальном экране."""
    mid = repo.get_ui_state(user)["message_id"]
    cb = make_callback_update(data, user_id=user, chat_id=user, message_id=mid, update_id=update_id)
    app.api.push_update(cb)
    await app.handle_update(cb)


async def send_text(app, user, text, message_id, chat_id=None):
    """Отправить личное сообщение от имени пользователя (ввод текста).

    Личный чат Telegram имеет type="private" (иначе App расценивает текст
    как групповой и не передаёт контроллеру).
    """
    upd = make_message(
        text,
        user_id=user,
        chat_id=chat_id if chat_id is not None else user,
        thread_id=None,
        message_id=message_id,
    )
    upd["message"]["chat"]["type"] = "private"
    await app.handle_update(upd)


def last_screen_text(api, repo, user):
    """Текст актуального UI-сообщения пользователя."""
    mid = repo.get_ui_state(user)["message_id"]
    return api.screen_text(user, mid)


def final_doc(repo, session_id):
    rows = [
        o
        for o in repo.outbox_by_session(session_id)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert rows, "финальный протокол не поставлен в outbox"
    return rows[0]["payload"]


async def send_cmd(app, text, uid=None, chat=None, mid=900):
    """Команда от инициатора в тестовом чате (E2E-05)."""
    upd = make_message(
        text,
        user_id=uid if uid is not None else INITIATOR,
        chat_id=chat if chat is not None else TEST_CHAT,
        thread_id=None,
        message_id=mid,
    )
    await app.handle_update(upd)
    return app.api.calls[-1]


class UnknownNameLLM(MockLLM):
    """MockLLM, пункты с незарегистрированным «Лёхой» помечает им как владельцем
    (mock сам имена не выдумывает — find_owner ищет только среди зарегистрированных,
    см. tests/test_pd_cycle.py)."""

    async def analyze_protocol(self, text, members):
        result = await super().analyze_protocol(text, members)
        items = []
        for i in result.items:
            if "лёха" in i.quote.lower() and i.owner is None:
                i = i.model_copy(update={"owner": "Лёха"})
            items.append(i)
        return result.model_copy(update={"items": items})


async def start_collecting(tmp_path, protocol=PROTOCOL, unknown=False, **extra):
    """Регистрация 4 участников + протокол + анализ -> COLLECTING.

    unknown=True: владелец п.4 «Лёха» не зарегистрирован — после анализа
    создаётся whois-запрос (§29).
    """
    app, repo, clock, api = make_app(tmp_path, llm=UnknownNameLLM() if unknown else None, **extra)
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    register(app, 5004, "Марк", "mark")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, protocol)
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    return app, repo, clock, api, sid


# ==== E2E-01 — обычный коммунар (§49) ====


async def test_e2e01_regular_member(tmp_path):
    app, repo, clock, api, sid = await start_collecting(tmp_path, protocol=PROTOCOL_49)
    uid = 5002  # Влад: назначены три вопроса (шаг 1 §49)

    # 1. Три вопроса назначены, 4-й — обсуждение, 5-й — решение (без исполнителя)
    vlad_qs = [q for q in repo.list_questions(sid) if q.assignee_id == uid]
    assert len(vlad_qs) == 3

    # 2. Получает первый вопрос без команды
    st = repo.get_ui_state(uid)
    q1 = vlad_qs[0]
    assert st["screen"] == {"s": "q", "qid": q1.id, "ver": q1.version}
    text = api.screen_text(uid, st["message_id"])
    assert "домофон" in text and "Статус: ⚪ Нет ответа" in text

    # 3. Нажимает «Сделано»
    await press(app, repo, uid, f"q{q1.id}:{q1.version}:st:d", 80001)
    assert repo.get_question(q1.id).status is Status.DONE

    # 4. Автоматически получает второй (приоритет 4 §22)
    st = repo.get_ui_state(uid)
    q2 = vlad_qs[1]
    assert st["screen"] == {"s": "q", "qid": q2.id, "ver": q2.version}, st["screen"]
    assert "расписание" in api.screen_text(uid, st["message_id"])

    # 5. Нажимает «В работе»
    await press(app, repo, uid, f"q{q2.id}:{q2.version}:st:i", 80002)
    assert repo.get_question(q2.id).status is Status.IN_PROGRESS

    # 6. Получает третий
    st = repo.get_ui_state(uid)
    q3 = vlad_qs[2]
    assert st["screen"] == {"s": "q", "qid": q3.id, "ver": q3.version}, st["screen"]
    assert "лампу" in api.screen_text(uid, st["message_id"])

    # 7. Нажимает «Нужно обсудить»
    await press(app, repo, uid, f"q{q3.id}:{q3.version}:st:w", 80003)
    q3f = repo.get_question(q3.id)
    assert q3f.status is Status.DISCUSSION
    assert q3f.category.value == "task", "задача осталась задачей (P11)"

    # 8. Автоматически попадает в «Мои вопросы» (приоритет 5)
    st = repo.get_ui_state(uid)
    assert st["screen"]["s"] == "qs", st["screen"]
    assert "Мои вопросы" in api.screen_text(uid, st["message_id"])

    # 9-10. Открывает 💬 у второго вопроса и добавляет комментарий
    await press(app, repo, uid, f"q{q2.id}:0:cm", 80004)
    assert repo.get_ui_state(uid)["screen"]["s"] == "cm"
    await send_text(app, uid, "защёлка встала, ждём саморезы", 80100)
    assert repo.get_question(q2.id).comment == "защёлка встала, ждём саморезы"

    # 11. Комментарий сохраняется: статус не затёрт
    assert repo.get_question(q2.id).status is Status.IN_PROGRESS
    # статус уже выбран -> UI-02 (через st-ветку статус не нужен)
    # для UI-04-пути: черновик требует выбор статуса — выбираем «В работе»
    st_screen = repo.get_ui_state(uid)
    if st_screen["screen"].get("s") == "cmst":
        await press(app, repo, uid, f"q{q2.id}:{q2.version}:st:i", 80005)

    # 12-13. /start -> «Мои вопросы» с тремя ответами
    start = make_message("/start", user_id=uid, chat_id=uid, thread_id=None, message_id=80200)
    await app.handle_update(start)
    shown = last_screen_text(api, repo, uid)
    assert "Мои вопросы" in shown
    assert "Всего: 3 · Отвечено: 3 · Без ответа: 0" in shown

    # 14. Финальный протокол: три статуса и комментарий у правильных пунктов
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    doc_text = final_doc(repo, sid)["text"]
    tasks_zone = doc_text.split("ЗАДАЧИ", 1)[1].split("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", 1)[0]
    assert "Статус: ✅ Сделано" in tasks_zone, tasks_zone
    assert "Статус: 🔄 В работе" in tasks_zone
    assert "Статус: 💬 Обсуждение" in tasks_zone
    assert "Ответ: защёлка встала, ждём саморезы" in tasks_zone
    assert tasks_zone.count("Ответственный: Влад") == 3


async def test_e2e01_step9_comment_button_opens_prompt(tmp_path):
    """Отдельная проверка шага 9: «💬» у строки списка открывает UI-03."""
    app, repo, clock, api, sid = await start_collecting(tmp_path, protocol=PROTOCOL_49)
    uid = 5002
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == uid)
    # все отвечены -> список
    await press(app, repo, uid, f"q{q.id}:{q.version}:st:d", 81001)
    await press(app, repo, uid, "qs", 81002)
    mid = repo.get_ui_state(uid)["message_id"]
    # находим на экране кнопку 💬 своего вопроса
    kb = api.screen_markup(uid, mid)
    flat = [b for row in kb.get("inline_keyboard", []) for b in row]
    cm_btn = next(b for b in flat if b["callback_data"] == f"q{q.id}:0:cm")
    assert cm_btn["text"] == "💬"
    await press(app, repo, uid, cm_btn["callback_data"], 81003)
    assert "Комментарий к вопросу" in last_screen_text(api, repo, uid)


# ==== E2E-02 — изменение ответственного (§50) ====


async def test_e2e02_reassign_owner(tmp_path):
    app, repo, clock, api, sid = await start_collecting(tmp_path)
    u1, u2 = 5002, 5003  # Влад -> Яся
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == u1)

    # 1. Вопрос пришёл (проверка автодоставки)
    assert repo.poll_delivery(sid, u1)["status"] == "sent"

    # 2-3. «Ошибка» -> «Другой ответственный»
    await press(app, repo, u1, f"q{q.id}:{q.version}:er", 82001)
    assert "Что не так" in last_screen_text(api, repo, u1)
    await press(app, repo, u1, f"q{q.id}:{q.version}:fw:0", 82002)
    assert "Кому передать" in last_screen_text(api, repo, u1)

    # 4-5. Выбирает другого ACTIVE: вопрос немедленно передан
    await press(app, repo, u1, f"q{q.id}:{q.version}:to:{u2}", 82003)
    q2 = repo.get_question(q.id)
    assert q2.assignee_id == u2 and q2.assignee_name == "Яся"
    assert q2.status is Status.NO_ANSWER and not q2.comment

    # 6. У первого старые кнопки перестают работать (версия выросла)
    old = make_callback_update(
        f"q{q.id}:{q.version}:st:d",
        user_id=u1,
        chat_id=u1,
        message_id=repo.get_ui_state(u1)["message_id"],
        update_id=82004,
    )
    app.api.push_update(old)
    await app.handle_update(old)
    assert repo.get_question(q.id).assignee_id == u2, "мутации нет"
    answers = [c for c in api.calls if c.method == "answerCallbackQuery"]
    assert any(c.payload.get("text") for c in answers), "получен alert об устаревании"

    # 7. Второму пришёл актуальный вопрос (dm_screens от передачи)
    st2 = repo.get_ui_state(u2)
    assert st2["screen"]["s"] == "q" and st2["screen"]["qid"] == q.id
    assert "домофон" in api.screen_text(u2, st2["message_id"])

    # 8. Второй отвечает
    await press(app, repo, u2, f"q{q.id}:{q2.version}:st:d", 82005)
    assert repo.get_question(q.id).status is Status.DONE

    # 9. В итоговом протоколе новый ответственный
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    doc_text = final_doc(repo, sid)["text"]
    assert "Статус: ✅ Сделано" in doc_text
    assert "Ответственный: Яся" in doc_text


# ==== E2E-03 — неизвестное имя (§51) ====


class ThreeTasksLLM(MockLLM):
    """Три пункта с «Лёхой» (задачи без зарегистрированного исполнителя)."""

    TEXTS = ("анонс", "газету", "инвентарь")

    async def analyze_protocol(self, text, members):
        result = await super().analyze_protocol(text, members)
        items = []
        for i in result.items:
            if any(t in i.quote for t in self.TEXTS) and i.owner is None:
                i = i.model_copy(update={"owner": "Лёха"})
            items.append(i)
        return result.model_copy(update={"items": items})


PROTOCOL_51 = """Протокол собрания 13 января

Присутствовали: Влад, Яся, Марк
Секретарь: Марк

1. Влад обещал починить домофон в подъезде.

2. Лёха напишет анонс в канал.

3. Лёха принесёт газету в почтовый ящик.

4. Лёха разберёт инвентарь в кладовке.
"""


async def test_e2e03_unknown_name(tmp_path, monkeypatch):
    # получатели детерминированы: Влад (занят) + Яся/Марк (свободны);
    # случайность выбора покрыта unit-тестами B08
    import commune_secretary.recognize as recognize

    def fixed_recipients(repo, exclude_session_id, count=3, seed=None):
        return [repo.get_member(u) for u in (5002, 5003, 5004)]

    monkeypatch.setattr(recognize, "pick_recipients", fixed_recipients)
    app, repo, clock, api, sid = await start_collecting(
        tmp_path, protocol=PROTOCOL_51, unknown=True
    )

    # 2. Один запрос на «Лёху» (§29.5, дедуп по нормализованному имени)
    reqs = repo.list_name_requests(sid)
    assert len(reqs) == 1
    req = reqs[0]
    # 3. Три разных ACTIVE-получателя (§29)
    recips = repo.list_recipients(req.id)
    assert {r["user_id"] for r in recips} == {5002, 5003, 5004}
    # 4-5. Занятый собственным опросом (Влад) получил запрос в очередь,
    # свободным экран отправлен немедленно
    queued = [r["user_id"] for r in recips if not r["message_id"]]
    delivered = [r["user_id"] for r in recips if r["message_id"]]
    assert queued == [5002], "занятому экран не отправлен (§22.1)"
    assert repo.list_open_requests_for(5002), "занятому запрос доступен в очереди"
    assert set(delivered) == {5003, 5004}

    # 6. Свободный отвечает первым — выбирает известного коммунара (§29.1)
    first = 5003  # Яся: whois-экран доставлен ей немедленно
    st = repo.get_ui_state(first)
    assert st["screen"]["s"] == "whois" and st["screen"]["rid"] == req.id
    await press(app, repo, first, f"r{req.id}:pk:5004", 83001)  # «Лёха» = Марк

    # 7. Ответ сохранён (resolution_user_id = tg_user_id выбранного Марка)
    req_f = repo.get_name_request(req.id)
    assert req_f.state is RequestState.RESOLVED and req_f.resolution_user_id == 5004
    # 9. Все три пункта сопоставлены Марку (§29.5)
    lekha_qs = [
        q
        for q in repo.list_questions(sid)
        if "Лёха" in (q.assignee_name or "") + " " + (q.owner_guess or "")
    ]
    assert len(lekha_qs) == 3
    assert all(q.assignee_id == 5004 for q in lekha_qs)
    assert all(q.assignee_name == "Марк" for q in lekha_qs)
    # 10. Вариант имени сохранён
    mark = repo.get_member(5004)
    assert "Лёха" in mark.name_variants
    # 8. Остальные waiting-получатели закрыты (try_resolve_request):
    # ни у кого запрос не открыт; строка выбранного — answered, прочих — closed
    others = [r["user_id"] for r in recips if r["user_id"] != first]
    for uid in others:
        assert not repo.list_open_requests_for(uid), "запрос удалён из их очередей"
        rec_row = next(r for r in repo.list_recipients(req.id) if r["user_id"] == uid)
        expected = "answered" if uid == 5004 else "closed"  # выбранный — answered
        assert rec_row["state"] == expected, rec_row
        # их экраны восстановлены (§29.4) — build_resume_screen по актуальному состоянию
    # 11. Старые callbacks ничего не меняют (данные уже закрыты)
    old = make_callback_update(
        f"r{req.id}:pk:5001",
        user_id=others[0],
        chat_id=others[0],
        message_id=None,
        update_id=83002,
    )
    app.api.push_update(old)
    await app.handle_update(old)
    req_f2 = repo.get_name_request(req.id)
    assert req_f2.state is RequestState.RESOLVED and req_f2.resolution_user_id == 5004, (
        "повторный callback не меняет resolution"
    )
    assert all(q.assignee_id == 5004 for q in lekha_qs), "назначения не изменились"

    # Документ: имя «Лёха» в исходнике, ответственный Марк (статус ⚪ —
    # Марку вопрос доставится, но в сценарии он не отвечал)
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    doc_text = final_doc(repo, sid)["text"]
    assert "Лёха напишет анонс" in doc_text, "исходный текст сохранён дословно"
    assert doc_text.count("Ответственный: Марк") == 3, "whois-результат в документе"


async def test_e2e03_whois_after_own_queue_busy_flow(tmp_path, monkeypatch):
    """§22.1: busy-получатель после обработки своего вопроса получает whois;
    повторный тик планировщика не дублирует экран."""
    import commune_secretary.recognize as recognize

    def fixed_recipients(repo, exclude_session_id, count=3, seed=None):
        return [repo.get_member(u) for u in (5002, 5003, 5004)]

    monkeypatch.setattr(recognize, "pick_recipients", fixed_recipients)
    app, repo, clock, api, sid = await start_collecting(
        tmp_path, protocol=PROTOCOL_51, unknown=True
    )
    req = repo.list_name_requests(sid)[0]
    recips = {r["user_id"]: r["message_id"] for r in repo.list_recipients(req.id)}
    busy = [uid for uid, mid in recips.items() if mid is None]
    assert busy, "есть занятые (в очереди)"
    busy_uid = busy[0]
    # занятый отвечает на свой вопрос -> контроллер показывает whois (§22.1)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == busy_uid)
    await press(app, repo, busy_uid, f"q{q.id}:{q.version}:st:d", 83101)
    st = repo.get_ui_state(busy_uid)
    assert st["screen"]["s"] == "whois", st["screen"]
    rid_shown = st["screen"]["rid"]
    assert rid_shown == req.id
    # доставленный через контроллер экран ДОСТУПЕН пользователю (edit его
    # актуального UI-сообщения); фиксация message_id в recipient-строке —
    # оптимизация контроллера: повторный тик не пересылает экран повторно,
    # потому что запрос больше не «undelivered» после связывания экрана с
    # актуальным сообщением пользователя
    # 11. повторный тик COLLECTING не создаёт вторую клавиатуру (§22)
    n_msgs_before = len(api.messages(busy_uid, "sendMessage"))
    clock.advance(minutes=1)
    await app.handle_scheduled(clock.now())
    assert len(api.messages(busy_uid, "sendMessage")) == n_msgs_before, "дубля whois нет"
    assert repo.get_ui_state(busy_uid)["screen"] == {"s": "whois", "rid": req.id, "page": 0}


# ==== E2E-04 — архивирование (§52, §27) ====


async def test_e2e04_archive_member(tmp_path):
    app, repo, clock, api, sid = await start_collecting(
        tmp_path, protocol=PROTOCOL_49, admin_user_id=5001
    )
    admin, victim = 5001, 5002  # Ян админ; Влад — архивируемый
    qs = [q for q in repo.list_questions(sid) if q.assignee_id == victim]
    assert len(qs) == 3, "у Влада три вопроса (шаг 1 §52)"
    # отвечаем за Влада один раз: архив не должен затереть ответ (§27)
    q_own = qs[0]
    await press(app, repo, victim, f"q{q_own.id}:{q_own.version}:st:d", 84001)

    # 2. Администратор архивирует его (сразу ax:<uid>, минуя карточку)
    await press(app, repo, admin, encode_admin("x", victim), 84002)
    assert repo.get_member(victim).membership_state is MembershipState.ARCHIVED

    # 3. Все рабочие кнопки пользователя неактуальны (K10/M12 §27)
    old_mid = repo.get_ui_state(victim)["message_id"]
    stale = make_callback_update(
        f"q{q_own.id}:{q_own.version}:st:i",
        user_id=victim,
        chat_id=victim,
        message_id=old_mid,
        update_id=84003,
    )
    app.api.push_update(stale)
    await app.handle_update(stale)
    assert repo.get_question(q_own.id).status is Status.DONE, "мутации нет"
    # архивному показывается экран «участие недоступно», ответ на callback
    # содержит понятную причину (не молчание)
    answers = [c for c in api.calls if c.method == "answerCallbackQuery"]
    assert answers, "callback архивного получил ответ"
    assert (answers[-1].payload.get("text") or "") != "", "причина отказа непустая"
    assert "недоступно" in last_screen_text(api, repo, victim).lower()

    # 5. Его варианты имени не участвуют в matcher и в списке передачи.
    # Список передачи (UI-06) проверяем ДО архивирования кнопкой ♻️ позже;
    # здесь — matcher-проверка и факт, что ARCHIVED-кнопки не работают (шаг 3).
    from commune_secretary.llm.base import members_to_refs
    from commune_secretary.matcher import match_name

    refs = members_to_refs(repo.list_active_members())
    assert match_name("Влад", refs) is None, "архивный исключён из matcher"
    assert all(m.tg_user_id != victim for m in repo.list_active_members())

    # 6. В итоговом протоколе: исходное имя + отсутствие ответа на его вопрос
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    doc_text = final_doc(repo, sid)["text"]
    tasks_zone = doc_text.split("ЗАДАЧИ", 1)[1].split("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", 1)[0]
    assert "Влад" in tasks_zone, "исходное имя сохранено (§27)"
    # отвеченный до архива вопрос сохранил статус; неотвеченные — «Нет ответа»
    assert "Статус: ✅ Сделано" in tasks_zone, "записанный ответ не удалён"
    assert "Ответственный: Влад" in tasks_zone
    assert tasks_zone.count("Статус: ⚪ Нет ответа") == 2, tasks_zone

    # 7-8. Восстановление: снова доступен для будущих назначений (§27)
    assert repo.get_member(victim).membership_state is MembershipState.ARCHIVED
    # restore через контроллер (кнопка ♻️ экрана архива)
    await press(app, repo, admin, encode_admin("r", victim), 84005)
    assert repo.get_member(victim).membership_state is MembershipState.ACTIVE
    refs2 = members_to_refs(repo.list_active_members())
    assert match_name("Влад", refs2) is not None, "варианты имени снова в matcher"


# ==== E2E-05 — тестовый цикл (§53) ====


async def test_e2e05_test_cycle(tmp_path):
    app, repo, clock, api = make_app(
        tmp_path,
        test_chat_id=TEST_CHAT,
        test_thread_id=TEST_THREAD,
        test_initiator_id=INITIATOR,
        test_only=True,
        # Явное разрешение тестовой рассылки: сценарий проверяет авторизованный
        # тестовый цикл с реальными опросами участников (по умолчанию при
        # TEST_ONLY опросы уходят только инициатору — безопасный дефолт).
        test_dm_all_members=True,
    )
    user = 5100
    register(app, user, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")  # исполнители задач из PROTOCOL
    register(app, 5004, "Марк", "mark")
    # 1-2. TEST_ONLY включён; протокол в тестовый топик
    assert app.settings.test_only is True
    upd = make_message(
        PROTOCOL, user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=85000
    )
    await app.handle_update(upd)
    assert repo.test_session() is not None
    # 10. Обычная недельная сессия не затронута (TEST_ONLY; проверка в конце —
    # после дедлайна callback отклонялся бы «⏳ Время вышло»)

    # 3. /test_start запускает mock-анализ
    call = await send_cmd(app, "/test_start", mid=85001)
    # /test_start асинхронный (пакет R): drain дожидается фонового анализа
    await app.drain()
    assert "Анализ протокола запущен" in call.payload["text"]
    sid = repo.test_session().id
    sess = repo.get_session(sid)
    assert sess.analysis_done and sess.state is SessionState.COLLECTING

    # 4. Бот автоматически отправил первый вопрос (в личку)
    st = repo.get_ui_state(user)
    assert st["screen"]["s"] == "q", st["screen"]
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == user)
    assert "домофон" in api.screen_text(user, st["message_id"])

    # 5. Участник отвечает
    await press(app, repo, user, f"q{q.id}:{q.version}:st:d", 85002)
    assert repo.get_question(q.id).status is Status.DONE

    # 6. Участник добавляет комментарий ко второму вопросу (Яся)
    q2 = next(q for q in repo.list_questions(sid) if q.assignee_id == 5003)
    await press(app, repo, 5003, f"q{q2.id}:{q2.version}:cm", 85003)
    await send_text(app, 5003, "анонс выйдет в пятницу", 85100)
    assert repo.get_question(q2.id).comment == "анонс выйдет в пятницу"

    # 7-8. /test_finish: итоговый протокол в тот же тестовый топик
    call = await send_cmd(app, "/test_finish", mid=85004)
    assert call.payload.get("message_thread_id") == TEST_THREAD
    sess = repo.get_session(sid)
    assert sess.state is SessionState.CLOSED and sess.published_at is not None
    doc_calls = [
        c
        for c in api.calls
        if c.method in ("sendMessage", "sendDocument")
        and c.payload.get("chat_id") == TEST_CHAT
        and "Актуализированный протокол"
        in (c.payload.get("text") or c.payload.get("caption") or "")
    ]
    assert doc_calls, "документ ушёл в тестовый топик"
    doc_text = doc_calls[-1].payload.get("text") or doc_calls[-1].payload.get("caption")
    assert "домофон" in doc_text
    assert "Статус: ✅ Сделано" in doc_text
    assert "Ответственный: Влад" in doc_text
    assert "Ответ: анонс выйдет в пятницу" in doc_text, "комментарий в документе"
    # в основной чат ничего не ушло
    assert not [c for c in api.calls if c.payload.get("chat_id") == CHAT]

    # 9. Повторный /test_finish не создаёт второй документ
    n_docs = sum(
        1
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part") and o["status"] == "sent"
    )
    assert n_docs == 1
    await send_cmd(app, "/test_finish", mid=85005)
    clock.advance(minutes=5)
    await app.handle_scheduled(clock.now())
    n_docs = sum(
        1
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part") and o["status"] == "sent"
    )
    assert n_docs == 1, "повторная команда/тик не дублируют"

    # 10. Обычная недельная сессия не затронута: TEST_ONLY выключил регулярный цикл
    clock.set_msk(2, 22, 5)  # вторник 22:05 — момент автосоздания сессии
    await app.handle_scheduled(clock.now())
    assert repo.active_regular_session() is None, "регулярная сессия не создана"
    assert not [c for c in api.calls if c.payload.get("chat_id") == CHAT]


# ==== E2E-06 — восстановление после перезапуска (§54) ====


async def test_e2e06_recovery(tmp_path):
    db_path = str(tmp_path / "recover.db")
    clock = FakeClock(TUE_START)
    api = FakeApi()
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=db_path,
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
    repo = Repo(connect(db_path))
    app = App(settings, repo, api, clock, UnknownNameLLM())
    # 1. Сессия с двумя активными пользователями
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, PROTOCOL_51)  # «Лёха» в п.2–4 -> whois-запрос
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id

    # 2. Вопросы доставлены (Владу — домофон)
    assert repo.poll_delivery(sid, 5002)["status"] == "sent"
    # 3. Один ответ сохранён
    q_vlad = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    await press(app, repo, 5002, f"q{q_vlad.id}:{q_vlad.version}:st:d", 86001)
    assert repo.get_question(q_vlad.id).status is Status.DONE
    # 4. Запрос неизвестного имени создан; 5. часть доставок в очереди
    # (Влад занят своим вопросом -> экран не отправлен, waiting message_id=NULL)
    reqs = repo.list_name_requests(sid)
    assert len(reqs) == 1 and reqs[0].state.value == "open"
    req = reqs[0]
    undelivered = [r for r in repo.list_recipients(req.id) if not r["message_id"]]
    delivered = [r for r in repo.list_recipients(req.id) if r["message_id"]]
    assert delivered and undelivered, "часть запросов в очереди (busy)"

    # 6-7. Остановка «процесса»: новый App на той же SQLite.
    # Новый FakeApi не знает старых message_id (edit -> «not found»): экраны
    # восстанавливаются новыми сообщениями, ID фиксируется в ui_state.
    api2 = FakeApi()
    repo2 = Repo(connect(db_path))
    app2 = App(settings, repo2, api2, clock, UnknownNameLLM())
    # 8. recover(): восстановление экранов без повторного анализа
    await app2.recover()
    sid2 = repo2.active_regular_session().id
    assert sid2 == sid, "та же сессия, анализ не повторялся"
    qs2 = repo2.list_questions(sid)
    assert len(qs2) == len(repo.list_questions(sid)), "вопросы не задублированы"
    assert repo2.get_question(q_vlad.id).status is Status.DONE, "ответ пережил перезапуск"
    assert repo2.get_name_request(req.id).state.value == "open", "запрос жив"
    # 9. Дубликатов нет: один запрос, один набор вопросов, у Влада один экран
    assert len(repo2.list_name_requests(sid)) == 1
    st_v = repo2.get_ui_state(5002)
    # §22: у Влада нет неотвеченных вопросов, но есть ожидающий запрос —
    # приоритет 3: восстановлен экран whois (не главная и не дубликат вопроса)
    assert st_v["screen"] == {"s": "whois", "rid": req.id, "page": 0}, st_v["screen"]

    # 10. Завершаем опросы и публикуем
    # Владу показываем whois из очереди (пересозданный экран восстановлен)
    st_reqs = repo2.list_open_requests_for(5002)
    if st_reqs:
        await press(app2, repo2, 5002, f"r{st_reqs[0].id}:nk", 86002)  # «Не знаю» (§29.2)
    clock.set(DEADLINE)
    await app2.handle_scheduled(clock.now())
    doc_text = final_doc(repo2, sid)["text"]
    assert "домофон" in doc_text
    assert "Статус: ✅ Сделано" in doc_text, "сохранённый ответ в документе"
    assert "Ответственный: Влад" in doc_text
    # имя осталось исходным (whois закрыт «Не знаю», §29.2)
    assert "Лёха напишет анонс" in doc_text


# ==== E2E-07 — итоговая публикация: сводка + приложения (живой дефект 16.11.2026) ====


# Полный тестовый корпус (29 пунктов, как в живой сессии 10): задачи трёх
# зарегистрированных исполнителей, решения, обсуждения и пункт с
# незарегистрированным «Лёхой». Каждый пункт начинается с TASK-маркера, поэтому
# MockLLM классифицирует его (без маркера формулировка ушла бы в обсуждение).
PROTOCOL_29 = """СОБРАНИЕ 13.01.26

Присутствовали: Гоша, Яся, Марк, Влад
Секретарь: Гоша

1. Надо купить кварцевые лампы за 4-5к из общего бюджета — Гоша займётся закупкой.
2. Надо починить домофон в подъезде — Гоша купит защёлку в выходные.
3. Надо подготовить квартальный отчёт — Гоша закончит к среде.
4. Надо оплатить домофонную компанию до конца месяца — Гоша заплатит по счёту.
5. Надо заменить проводку в коридоре — Гоша согласует электрика на неделе.
6. Надо повесить полку на кухне — Яся исполнитель, дедлайн в субботу.
7. Надо привезти дрова на склад — Марк отвечает за доставку топлива.
8. Надо разобрать кладовку — Влад займётся в выходные по плану.
9. Надо починить смеситель на кухне — Яся договорится с мастером.
10. Надо купить барные стулья — Марк закажет доставку на склад.
11. Нужно решить, пускаем ли гостей из Питера в подвал — человек 10.
12. Голосуем за перенос фрижной закупки на Алексеевскую — забирать за 900р.
13. Решим вопрос с оплатой интернета на общем собрании.
14. Нужно решить, покупаем ли новый коврик в прихожую.
15. Решим, в какую комнату переставить шкаф под аквариум.
16. Решим вопрос о дежурстве по ведению собрания на квартал.
17. Нужно решить, чинить ли старую стиральную машину или покупать новую.
18. Обсудим использование проектора для маппинга на мох.
19. Проведём встречу по киноклубу: обсудим фильм про коммунаров.
20. Пригласим на лекцию про кооперацию соседей из дома напротив.
21. Почитаем вслух устав коммуны на следующей встрече.
22. Проведём мастер-класс по ремонту велосипедов для желающих.
23. Надо найти место для склада декораций — Лёха обещал помочь.
24. Надо заказать инфоплакаты в нормальном размере, яркие цвета.
25. Надо повесить расписание дежурств на видное место.
26. Надо разобрать зелёную коробку с никчемостями.
27. Надо докрасить окно изнутри кухни — купить белую краску.
28. Надо установить камеру во дворе — кабель уже проложен.
29. Надо заменить наличник на двери кухни — замер уже сделан.
"""

GOSHA = 5100  # инициатор теста = единственный получатель личных опросов (TEST_ONLY)


async def _seed_test_cycle_29(tmp_path, **extra):
    """Тестовая сессия с 29 вопросами: протокол -> /test_start -> опрос инициатора."""
    app, repo, clock, api = make_app(
        tmp_path,
        llm=UnknownNameLLM(),
        test_chat_id=TEST_CHAT,
        test_thread_id=TEST_THREAD,
        test_initiator_id=GOSHA,
        test_only=True,
        **extra,
    )
    for uid, name in ((GOSHA, "Гоша"), (5003, "Яся"), (5004, "Марк"), (5005, "Влад")):
        register(app, uid, name)
    upd = make_message(
        PROTOCOL_29, user_id=GOSHA, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=85000
    )
    await app.handle_update(upd)
    await send_cmd(app, "/test_start", uid=GOSHA, mid=85001)
    await app.drain()
    sid = repo.test_session().id
    return app, repo, clock, api, sid


async def test_e2e07_final_publication_structured_report(tmp_path):
    """E2E-07: /test_finish публикует ЧИТАЕМУЮ структурированную сводку + приложения.

    Живой дефект 16.11.2026: публикация была смесью сырого текста протокола и
    обрывков вопросов без внятных статусов (rich-часть 1/3 -> failed с 400). Здесь
    проверяются итоговый документ и то, что РЕАЛЬНО уходит в Telegram: части сводки,
    архивный TXT сводки и дословный недельный исходник, адрес (тестовый топик).
    """
    app, repo, clock, api, sid = await _seed_test_cycle_29(tmp_path, use_rich="on")

    # 1. Проанализированы все 29 пунктов, сессия в опросе
    qs = repo.list_questions(sid)
    assert len(qs) == 29, "все пункты корпуса стали вопросами"
    assert {q.local_no for q in qs} == set(range(1, 30))
    assert repo.get_session(sid).state is SessionState.COLLECTING
    assert Counter(q.category for q in qs) == {
        Category.TASK: 17,
        Category.DECISION: 8,
        Category.DISCUSSION: 4,
    }

    # 2. TEST_ONLY: личный опрос доставлен ТОЛЬКО инициатору — остальных не
    #    беспокоили (молчание людей не приписывается им в документе).
    delivery = repo.list_poll_delivery(sid)
    assert [r["user_id"] for r in delivery] == [GOSHA]
    assert delivery[0]["status"] == "sent"
    assert any(e["kind"] == "test_dm_skipped" for e in repo.last_log(60))

    # 3. Смешанные ответы инициатора: сделано / в работе / комментарий / молчание
    mine = [q for q in qs if q.assignee_id == GOSHA and not q.not_task]
    assert len(mine) == 5, "инициатор назначен на пять задач из корпуса"
    await press(app, repo, GOSHA, f"q{mine[0].id}:{mine[0].version}:st:d", 90001)
    await press(app, repo, GOSHA, f"q{mine[1].id}:{mine[1].version}:st:i", 90002)
    q_cm = repo.get_question(mine[2].id)
    await press(app, repo, GOSHA, f"q{q_cm.id}:{q_cm.version}:cm", 90003)
    await send_text(app, GOSHA, "оплатил по счёту, жду подтверждения", 90004)
    # mine[3] и mine[4] остаются без ответа (опрос доставлен -> «ответ не получен»)

    # 4. «Это не задача»: своя задача -> общее решение (переклассификация в БД)
    q_nt = repo.get_question(mine[3].id)
    await press(app, repo, GOSHA, f"q{q_nt.id}:{q_nt.version}:nt", 90005)
    await press(app, repo, GOSHA, f"q{q_nt.id}:{q_nt.version}:nc:r", 90006)
    q_nt = repo.get_question(q_nt.id)
    assert q_nt.not_task is True
    assert q_nt.category is Category.DECISION
    assert q_nt.status is Status.NEEDS_DECISION
    assert q_nt.version == 2, "переклассификация подняла версию"

    # 5. Публикация
    await send_cmd(app, "/test_finish", uid=GOSHA, mid=85002)
    sess = repo.get_session(sid)
    assert sess.state is SessionState.CLOSED and sess.published_at is not None

    # 6. Снимок — источник правды: статусы публикации совпадают с БД на момент фиксации
    snap = repo.get_snapshot(sid)
    assert snap is not None
    snap_by_id = {q["id"]: q for q in snap["questions"]}
    for q in repo.list_questions(sid):
        assert snap_by_id[q.id]["status"] == q.status.value, "статус в снимке = БД"
        assert snap_by_id[q.id]["category"] == q.category.value
    assert snap_by_id[q_nt.id]["not_task"] is True
    assert snap_by_id[q_nt.id]["category"] == "decision"

    # 7. Готовый документ: структура и читаемость (детерминированно из снимка)
    doc = build_final_document(snap)
    assert doc.text.splitlines()[0] == "📋 Актуализированный протокол"
    assert "Собрание: 13.01.2026" in doc.text, "дата СОБРАНИЯ из шапки (не дата отчёта)"
    assert "Актуализация: 13.01.2026 (МСК)" in doc.text
    assert "Вопросов: 29" in doc.text
    for title in ("ЗАДАЧИ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", "ОБСУЖДЕНИЯ", "КТО НЕ ОТВЕТИЛ"):
        assert title in doc.text, f"раздел {title} присутствует"
    # статусы — ровно словарь домена (icon/title), без выдуманных формулировок
    assert "Статус: ✅ Сделано" in doc.text
    assert "Статус: 🔄 В работе" in doc.text
    assert "Ответ: оплатил по счёту, жду подтверждения" in doc.text
    assert "Ответ: — Ответ не получен (опрос доставлен)" in doc.text
    # отсутствие ответа объяснено у КОНКРЕТНОГО вопроса, и причина не обвиняет человека
    assert "Ответ: — Не опрашивался (тестовый режим)" in doc.text
    assert "Ответ: — Ответственный не зарегистрирован — опрос не доставлялся" in doc.text
    # задача -> общее решение попала в «ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ» с текущим типом
    decisions_zone = doc.text.split("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", 1)[1].split("ОБСУЖДЕНИЯ", 1)[0]
    assert _short_heading(q_nt.source_text) in decisions_zone
    assert "Статус: 🗳️ Нужно решение собрания" in decisions_zone
    assert "Не опрашивались (тестовый режим" in doc.text
    assert "ОТВЕТСТВЕННЫЕ НЕ ЗАРЕГИСТРИРОВАНЫ" in doc.text
    assert "Лёха" in doc.text

    # 8. Сохранность: исходник дословен, каждый блок/вопрос — ровно один раз
    ok, missing = preserve_check(snap)
    assert ok is True, missing

    # 9. Что ФАКТИЧЕСКИ ушло в Telegram: сводка + архив сводки + дословный исходник
    rich = api.messages(TEST_CHAT, "sendRichMessage")
    assert rich, "сводка ушла rich-сообщениями"
    for c in rich:
        assert c.payload.get("message_thread_id") == TEST_THREAD
    combined = "\n".join(flat_text_of(c.payload["rich_message"]["blocks"]) for c in rich)
    assert "📋 Актуализированный протокол" in combined
    assert "Статус: ✅ Сделано" in combined
    docs = api.messages(TEST_CHAT, "sendDocument")
    names = [c.payload["filename"] for c in docs]
    assert any(n.startswith("protocol_13") for n in names), "архивный TXT сводки"
    assert "protocol_source_13012026.txt" in names, "дословный недельный исходник"
    for c in docs:
        assert c.payload.get("message_thread_id") == TEST_THREAD
    src = next(c for c in docs if "protocol_source_" in c.payload["filename"])
    src_text = src.payload["document"].decode("utf-8")
    for line in PROTOCOL_29.splitlines():
        if line.strip():
            assert line.strip() in src_text, f"строка корпуса потеряна: {line!r}"
    assert "Ответственный:" not in src_text, "исходник дословный, без статусных строк"

    # 10. В основной чат ничего не утекло; outbox доставил все части без потерь
    assert not [c for c in api.calls if c.payload.get("chat_id") == CHAT]
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert rows and all(o["status"] == "sent" for o in rows), "ни одна часть не осталась failed"


async def test_e2e07b_rich_modes_produce_readable_summary(tmp_path):
    """E2E-07b: сводка читаема при use_rich=on/auto/off — в Telegram-payload'ах
    есть статусы, и ни одна outbox-запись не осталась failed."""
    for mode in ("on", "auto", "off"):
        app, repo, clock, api, sid = await _seed_test_cycle_29(tmp_path / mode, use_rich=mode)
        qs = repo.list_questions(sid)
        mine = [q for q in qs if q.assignee_id == GOSHA and not q.not_task]
        await press(app, repo, GOSHA, f"q{mine[0].id}:{mine[0].version}:st:d", 91001)
        await send_cmd(app, "/test_finish", uid=GOSHA, mid=91002)

        doc_text = final_doc(repo, sid)["text"]
        assert "📋 Актуализированный протокол" in doc_text
        assert "Статус: ✅ Сделано" in doc_text

        summary_payloads: list[str] = []
        for c in api.messages(TEST_CHAT):
            if c.method == "sendRichMessage":
                summary_payloads.append(flat_text_of(c.payload["rich_message"]["blocks"]))
            elif c.method == "sendMessage" and "Актуализированный протокол" in (
                c.payload.get("text") or ""
            ):
                summary_payloads.append(c.payload["text"])
            elif c.method == "sendDocument" and "protocol_source_" not in c.payload["filename"]:
                summary_payloads.append(c.payload["document"].decode("utf-8"))
        joined = "\n".join(summary_payloads)
        assert "Статус: ✅ Сделано" in joined, f"статус потерян в Telegram при use_rich={mode}"
        assert "Ответственный:" in joined
        rows = [
            o
            for o in repo.outbox_by_session(sid)
            if o["kind"] in ("final_protocol", "final_protocol_part")
        ]
        assert rows and all(o["status"] == "sent" for o in rows), f"не доставлено при {mode}"
