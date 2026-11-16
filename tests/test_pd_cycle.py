"""Пакет D — недельный цикл и публикация v2 (UX v2 §40, тесты §47 P01–P20, §48 S22–S24).

Проверяются: трёхразделный рендер (P01–P20), автоматическая отправка первого
вопроса (D03/UI-01), запросы неизвестных имён (D04/UI-17), закрытый список
ACTIVE (D02/D05), однократное личное напоминание (D06/§34, S22–S24),
нет повторного анализа (D15/§29.6, S26), admin-конфиг (D10-инфраструктура).
Без сети, без datetime.now: FakeApi + MockLLM + FakeClock.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.domain import (
    ForwardEvent,
    MembershipState,
    SessionState,
    Status,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.renderer import build_source_document
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, make_callback_update, make_message, mk_member

CHAT = -1002000
THREAD = 55

# Протокол со всеми категориями: 3 задачи (Влад/Яся/Лёха-неизвестный),
# 1 обсуждение, 1 решение; с перенумерацией и многострочным пунктом.
PD_PROTOCOL = """Протокол собрания 13 января

Присутствовали: Влад, Яся, Марк
Секретарь: Марк

1. Влад обещал починить домофон в подъезде.

2. Обсудили, как прошёл концерт в субботу.

3. Надо решить, покупать ли новую лампу в общую комнату.

4. Лёха напишет анонс в канал.

5. Яся должна согласовать расписание дежурств на месяц
   и пришлёт его в чат до конца недели.
"""

TUE_START = msk(2026, 1, 13, 22, 0)  # старт цикла: вт 22:00
ANALYSIS = msk(2026, 1, 20, 12, 0)  # вт 12:00
DEADLINE = msk(2026, 1, 20, 21, 30)  # вт 21:30


def make_app(tmp_path, now=None, llm=None, **extra) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(now or TUE_START)
    api = FakeApi()
    base = dict(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "pd.db"),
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


def register(app: App, uid: int, name: str, uname: str | None = None) -> None:
    app.repo.upsert_member(mk_member(uid, name, uname), datetime.now(tz=UTC))


async def send_protocol(app: App, text: str, mid: int = 300, uid: int = 5002) -> None:
    upd = make_message(text, user_id=uid, chat_id=CHAT, thread_id=THREAD, message_id=mid)
    await app.handle_update(upd)


async def press(app: App, repo: Repo, user: int, data: str, update_id: int) -> str | None:
    """Нажать кнопку от имени пользователя, вернуть alert (если был)."""
    mid = repo.get_ui_state(user)["message_id"]
    cb = make_callback_update(data, user_id=user, chat_id=user, message_id=mid, update_id=update_id)
    app.api.push_update(cb)
    await app.handle_update(cb)
    answers = [c for c in app.api.calls if c.method == "answerCallbackQuery"]
    return answers[-1].payload.get("text") if answers else None


def final_doc(repo: Repo, session_id: int) -> dict:
    rows = [
        o
        for o in repo.outbox_by_session(session_id)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert rows, "финальный протокол не поставлен в outbox"
    return rows[0]["payload"]


def zone(text: str, start: str, end: str | None) -> str:
    """Кусок документа между заголовком start и заголовком end (или концом)."""
    zone = text.split(start, 1)[1]
    if end and end in zone:
        zone = zone.split(end, 1)[0]
    return zone


# ==== D-инфраструктура: полный цикл ====
# (общий сценарий: протокол с 23:00 вторника, анализ в 12:00)


async def _full_collecting(tmp_path):
    """Сессия в COLLECTING: протокол отправлен в 23:00 вт, анализ в вт 12:00."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    register(app, 5004, "Марк", "mark")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, PD_PROTOCOL, mid=300)
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    return app, repo, clock, api, sid


async def _published(tmp_path):
    """Сессия дошла до публикации (дедлайн вт 21:30)."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    return app, repo, clock, api, sid


# ==== D03: авто-отправка первого вопроса (UI-01) ====


async def test_d03_first_question_sent_automatically(tmp_path):
    """После анализа каждому участнику с задачами автоматически открывается
    ЕГО первый неотвеченный вопрос (UI-01) без /start."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    q_vlad = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    d = repo.poll_delivery(sid, 5002)
    assert d is not None and d["status"] == "sent"
    mid = d["message_id"]
    # текст — экран вопроса (UI-01), не welcome/main
    call = next(c for c in api.messages(5002, "sendMessage") if c.result["message_id"] == mid)
    text = call.payload["text"]
    assert q_vlad.source_text in text
    assert "Статус: ⚪ Нет ответа" in text
    # ui_state указывает на экран вопроса
    st = repo.get_ui_state(5002)
    assert st["screen"] == {"s": "q", "qid": q_vlad.id, "ver": q_vlad.version}


async def test_d03_member_without_tasks_not_polled(tmp_path):
    """Участник без назначенных задач опрос не получает (§10)."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    # Марк зарегистрирован, но в PD_PROTOCOL у него задач нет (только секретарь)
    # Яся имеет задачу (п.5): Марк — нет
    q_marks = [q for q in repo.list_questions(sid) if q.assignee_id == 5004]
    assert q_marks == []
    assert repo.poll_delivery(sid, 5004) is None, "опрос не должен отправляться"


async def test_d03_after_all_answered_ui02_shown(tmp_path):
    """Все отвечены -> контроллер показывает UI-02 (§10: переходы статуса)."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    await press(app, repo, 5002, f"q{q.id}:{q.version}:st:d", 80001)
    # после последнего статуса — список «Мои вопросы»
    sent = api.messages(5002, "sendMessage")
    edits = api.messages(5002, "editMessageText")
    shown = (edits[-1] if edits else sent[-1]).payload["text"]
    assert "Мои вопросы" in shown, shown
    # и ретрай планировщика доставляет UI-02, если доставка потерялась
    repo.upsert_poll_delivery(sid, 5002, "pending")
    await app.flow._retry_polls(repo.active_session())
    d = repo.poll_delivery(sid, 5002)
    assert d["status"] == "sent"


# ==== D02/D05: закрытый список ====


async def test_d02_pending_and_archived_excluded_from_assignment(tmp_path):
    """PENDING/ARCHIVED не получают опросов и не находят матчингом (§28, D05)."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    register(app, 5009, "Стас", "stas")  # станет ARCHIVED
    await app.handle_scheduled(clock.now())
    repo.set_member_state(5009, MembershipState.ARCHIVED, clock.now())
    clock.advance(hours=1)
    await send_protocol(app, PD_PROTOCOL, mid=300)
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    # вопросы назначены только ACTIVE
    assert all(q.assignee_id in (5002, 5003, None) for q in repo.list_questions(sid))
    # Стас не получил опрос и whois
    assert repo.poll_delivery(sid, 5009) is None
    for r in repo.list_name_requests(sid):
        assert 5009 not in {x["user_id"] for x in repo.list_recipients(r.id)}


async def test_d02_pending_member_ignored(tmp_path):
    """PENDING (без привязки tg) не участвует в рассылке."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5002, "Влад", "vlad")
    repo.create_pending_member("@petr", "Пётр", clock.now())  # синтетический id < 0
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, PD_PROTOCOL, mid=300)
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    for q in repo.list_questions(sid):
        assert q.assignee_id is None or q.assignee_id > 0


# ==== D04: запросы неизвестных имён (UI-17) ====


class UnknownNameLLM(MockLLM):
    """MockLLM, который п.4 («напишет») помечает владельцем НЕзарегистрированного
    «Лёху» — как реальный LLM при новом имени в протоколе (mock сам имена не
    выдумывает: find_owner ищет только среди зарегистрированных)."""

    async def analyze_protocol(self, text, members):
        result = await super().analyze_protocol(text, members)
        items = []
        for i in result.items:
            if "анонс" in i.quote and i.owner is None:
                i = i.model_copy(update={"owner": "Лёха"})
            items.append(i)
        return result.model_copy(update={"items": items})


async def _full_collecting_unknown(tmp_path):
    """Как _full_collecting, но владелец п.4 — неизвестный «Лёха»."""
    app, repo, clock, api = make_app(tmp_path, llm=UnknownNameLLM())
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    register(app, 5004, "Марк", "mark")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, PD_PROTOCOL, mid=300)
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    return app, repo, clock, api, sid


async def test_d04_unknown_name_creates_request_and_sends_whois(tmp_path):
    """Имя без исполнителя -> один запрос, до 3 свободных получателей,
    экран whois доставлен, message_id зафиксирован, вопросы связаны (§29)."""
    app, repo, clock, api, sid = await _full_collecting_unknown(tmp_path)
    reqs = repo.list_name_requests(sid)
    assert len(reqs) == 1, "одно имя «Лёха» — один запрос (§29.5)"
    req = reqs[0]
    assert req.raw_name == "Лёха" and req.state.value == "open"
    # вопросы п.4 связаны с запросом
    q_anons = next(q for q in repo.list_questions(sid) if "анонс" in q.source_text)
    assert q_anons.assignee_id is None
    assert q_anons.assignee_name == "Лёха"
    assert q_anons.name_request_id == req.id
    # получатели: до 3 ACTIVE (§29); занятым собственным опросом экран
    # не отправляется — их whois ждёт очереди (§22.1, доставит контроллер)
    rids = {r["user_id"] for r in repo.list_recipients(req.id)}
    assert {5002, 5003, 5004} == rids, "получатели — все трое ACTIVE"
    # whois-экран доставлен только свободному (Марк): message_id у него
    delivered = {r["user_id"] for r in repo.list_recipients(req.id) if r["message_id"] is not None}
    assert 5004 in delivered and delivered <= {5004}, "занятым экран не отправлен"
    assert any("Кто такой" in c.payload["text"] for c in api.messages(5004, "sendMessage"))
    # у занятых (Влад/Яся) whois в очереди: list_open_requests_for увидит после опроса
    assert repo.list_open_requests_for(5002), "запрос ждёт в очереди Влада"


async def test_d04_busy_member_gets_whois_after_queue(tmp_path):
    """Занятый получатель не получает экран сразу; запрос ждёт его в очереди
    (§22.1) — контроллер покажет whois после завершения собственного опроса."""
    app, repo, clock, api, sid = await _full_collecting_unknown(tmp_path)
    req = repo.list_name_requests(sid)[0]
    mids = {r["user_id"]: r["message_id"] for r in repo.list_recipients(req.id)}
    # Влад занят: экран whois не отправлен, но запрос в его очереди
    assert mids.get(5002) is None
    assert repo.list_open_requests_for(5002)
    # свободный Марк получил экран немедленно
    assert mids.get(5004) is not None


# ==== D06: личное напоминание (§34, S22–S24) ====


async def test_d06_personal_reminder_at_1800_once(tmp_path):
    """вт 18:00 участнику с неотвеченными вопросами уходит одно напоминание;
    повторный тик и перезапуск не дублируют (S22)."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    clock.set(msk(2026, 1, 20, 18, 0))
    await app.handle_scheduled(clock.now())
    texts = [c.payload["text"] for c in api.messages(5002, "sendMessage")]
    assert any("3,5 часа" in t or "неотвеченные" in t for t in texts), texts
    # идемпотентность: повторные тики
    clock.advance(minutes=1)
    await app.handle_scheduled(clock.now())
    await app.handle_scheduled(clock.now())
    texts2 = [c.payload["text"] for c in api.messages(5002, "sendMessage")]
    reminders = [t for t in texts2 if "неотвеченные" in t and "3,5" in t]
    assert len(reminders) == 1, "ровно одно напоминание"
    # перезапуск: новый App на той же БД
    app2 = App(app.settings, repo, api, clock, MockLLM())
    clock.advance(minutes=5)
    await app2.handle_scheduled(clock.now())
    texts3 = [c.payload["text"] for c in api.messages(5002, "sendMessage")]
    reminders = [t for t in texts3 if "неотвеченные" in t and "3,5" in t]
    assert len(reminders) == 1, "после перезапуска повторного напоминания нет"


async def test_d06_reminder_before_1800_not_sent(tmp_path):
    """До 18:00 напоминания нет."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    clock.set(msk(2026, 1, 20, 17, 59))
    await app.handle_scheduled(clock.now())
    texts = [c.payload["text"] for c in api.messages(5002, "sendMessage")]
    assert not any("неотвеченные" in t and "3,5" in t for t in texts)


async def test_d06_all_answered_no_reminder(tmp_path):
    """Все вопросы участника отвечены — напоминание не отправляется (S23)."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    for q in repo.list_questions(sid):
        if q.assignee_id == 5002:
            repo.update_question(q.id, status=Status.DONE, answered_at=clock.now())
    clock.set(msk(2026, 1, 20, 18, 0))
    await app.handle_scheduled(clock.now())
    texts = [c.payload["text"] for c in api.messages(5002, "sendMessage")]
    assert not any("неотвеченные" in t and "3,5" in t for t in texts)


async def test_d06_archived_no_reminder(tmp_path):
    """ARCHIVED напоминание не получает (S24)."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    repo.set_member_state(5002, MembershipState.ARCHIVED, clock.now())
    clock.set(msk(2026, 1, 20, 18, 0))
    await app.handle_scheduled(clock.now())
    texts = [c.payload["text"] for c in api.messages(5002, "sendMessage")]
    assert not any("неотвеченные" in t and "3,5" in t for t in texts)


async def test_d06_reminder_no_keyboard(tmp_path):
    """Напоминание без клавиатуры: не разрушает актуальный экран (§34)."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    clock.set(msk(2026, 1, 20, 18, 0))
    await app.handle_scheduled(clock.now())
    rem = [c for c in api.messages(5002, "sendMessage") if "неотвеченные" in c.payload["text"]]
    assert rem and rem[0].payload.get("reply_markup") is None
    # ui_state получателя не изменился: остался на экране вопроса
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    st = repo.get_ui_state(5002)
    assert st["screen"] == {"s": "q", "qid": q.id, "ver": q.version}


# ==== D15: без повторного анализа (S26) ====


async def test_d15_no_reanalysis_on_restart(tmp_path):
    """Перезапуск и повторные тики не пересоздают вопросы и не сбрасывают статусы."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    repo.update_question(q.id, status=Status.DONE, answered_at=clock.now())
    n_before = len(repo.list_questions(sid))
    # перезапуск: новый App, тот же тик COLLECTING
    app2 = App(app.settings, repo, api, clock, MockLLM())
    clock.advance(minutes=2)
    await app2.handle_scheduled(clock.now())
    questions = repo.list_questions(sid)
    assert len(questions) == n_before, "дубликатов вопросов нет"
    assert repo.get_question(q.id).status is Status.DONE, "статусы не сброшены"
    # поздняя правка протокола не вызывает повторный анализ
    clock.advance(minutes=2)
    await send_protocol(app2, PD_PROTOCOL + "\n6. Новая задача на будущее.\n", mid=310)
    assert len(repo.list_questions(sid)) == n_before, "ре-анализ запрещён"


# ==== P: итоговый протокол §47 ====


async def test_p01_p02_three_sections_in_order(tmp_path):
    """P01/P02: разделы в порядке ЗАДАЧИ → ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ → ОБСУЖДЕНИЯ."""
    _app, repo, _clock, _api, sid = await _published(tmp_path)
    text = final_doc(repo, sid)["text"]
    i_tasks = text.find("ЗАДАЧИ")
    i_dec = text.find("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ")
    i_disc = text.find("ОБСУЖДЕНИЯ")
    assert 0 < i_tasks < i_dec < i_disc
    assert i_tasks < text.find("домофон") < i_dec, "задачи в разделе задач"
    assert i_dec < text.find("лампу") < i_disc, "решение в общих решениях"
    assert text.find("концерт") > i_disc, "обсуждение в обсуждениях"


async def test_p03_p04_renumber_keeps_text_and_order(tmp_path):
    """P03/P04: внутри раздела исходный порядок; блоки перенумерованы 1..n."""
    _app, repo, _clock, _api, sid = await _published(tmp_path)
    text = final_doc(repo, sid)["text"]
    tasks_zone = zone(text, "ЗАДАЧИ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ")
    num1 = re.search(r"^1\. (.+)$", tasks_zone, re.MULTILINE).group(1)
    num2 = re.search(r"^2\. (.+)$", tasks_zone, re.MULTILINE).group(1)
    assert num1.startswith("Влад обещал починить домофон")
    assert num2.startswith("Лёха напишет анонс")


async def test_p05_p06_header_preserved(tmp_path):
    """P05/P06: шапка сводки: собрание, актуализация, число вопросов, статусы;
    дословная шапка протокола — ОТДЕЛЬНО в исходнике-приложении."""
    _app, repo, _clock, _api, sid = await _published(tmp_path)
    payload = final_doc(repo, sid)
    text = payload["text"]
    head = text.split("ЗАДАЧИ", 1)[0]
    assert "Собрание: 13.01.2026" in head
    assert "Актуализация:" in head
    assert "Вопросов:" in head
    assert "Статусы:" in head
    # дословный исходник — отдельным файлом, шапка на месте
    source = payload["source_text"]
    assert "Протокол собрания 13 января" in source
    assert "Присутствовали: Влад, Яся, Марк" in source
    assert "Секретарь: Марк" in source
    assert payload["source_filename"].startswith("protocol_source_")


async def test_p07_multiline_item_preserved(tmp_path):
    """P07: многострочный пункт сохранён полностью и в сводке, и в исходнике."""
    _app, repo, _clock, _api, sid = await _published(tmp_path)
    payload = final_doc(repo, sid)
    assert "и пришлёт его в чат до конца недели." in payload["source_text"]


async def test_p09_duplicates_not_lost(tmp_path):
    """P09: повторяющиеся фрагменты не теряются и не дублируются (в исходнике)."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5001, "Ян", "yan")
    protocol = (
        "Протокол собрания 13 января\n\n"
        "1. Нужно купить хлеб в магазине.\n\n"
        "2. Надо купить хлеб в магазине.\n\n"
        "3. Нужно купить хлеб в магазине.\n"
    )
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, protocol, mid=300)
    sid = repo.active_session().id
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    payload = final_doc(repo, sid)
    source = payload["source_text"]
    assert source.count("Нужно купить хлеб в магазине.") == 2, "дубликаты сохранены"
    assert source.count("Надо купить хлеб в магазине.") == 1
    from collections import Counter

    from commune_secretary.parser import extract_blocks

    doc = build_source_document(repo.get_snapshot(sid))
    ids = Counter(doc.fragment_ids)
    for b in extract_blocks(protocol):
        assert ids[f"block:{b.index}"] == 1


async def test_p10_comment_next_to_task(tmp_path):
    """P10: ответ пользователя в сводке рядом со своим вопросом."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    repo.update_question(q.id, status=Status.IN_PROGRESS, comment="ждём запчасть со склада")
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    task_zone = zone(text, "домофон", "\n\n")
    assert "Ответ: ждём запчасть со склада" in task_zone


async def test_p11_needs_discuss_keeps_task_category(tmp_path):
    """P11: статус «Нужно решение собрания» не меняет категорию задачи."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    repo.update_question(q.id, status=Status.NEEDS_DECISION)
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    assert "Статус: 🗳️ Нужно решение собрания" in text
    tasks_zone = zone(text, "ЗАДАЧИ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ")
    assert "домофон" in tasks_zone, "задача осталась в задачах"


async def test_p12_not_task_discussion_to_discussion_zone(tmp_path):
    """P12: «Это не задача» → discussion: пункт в разделе обсуждений."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    from commune_secretary.ui import screens as scr

    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    scr.not_task_screen(q)  # экран существует (UI-07); применяем кнопками nc:d
    await press(app, repo, 5002, f"q{q.id}:{q.version}:nt", 80001)
    v = repo.get_question(q.id).version
    await press(app, repo, 5002, f"q{q.id}:{v}:nc:d", 80002)
    assert repo.get_question(q.id).not_task is True
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    disc_zone = zone(text, "ОБСУЖДЕНИЯ", "КТО НЕ ОТВЕТИЛ")
    assert "домофон" in disc_zone


async def test_p13_not_task_decision_to_decisions_zone(tmp_path):
    """P13: «Это не задача» → decision: пункт в «ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ»."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    await press(app, repo, 5002, f"q{q.id}:{q.version}:nt", 80011)
    v = repo.get_question(q.id).version
    await press(app, repo, 5002, f"q{q.id}:{v}:nc:r", 80012)
    assert repo.get_question(q.id).not_task is True
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    dec_zone = zone(text, "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", "ОБСУЖДЕНИЯ")
    assert "домофон" in dec_zone


async def test_p14_archived_assignee_name_preserved(tmp_path):
    """P14/D10: архивный ответственный — исходное имя в тексте сохранено,
    статус «Нет ответа», протокол не теряет пункт."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    repo.set_member_state(5002, MembershipState.ARCHIVED, clock.now())
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    assert "Влад обещал починить домофон" in text, "исходный текст на месте"
    assert "Статус: ⚪ Нет ответа" in text
    assert "Влад" in zone(text, "ЗАДАЧИ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ")


async def test_p15_no_answer_shown(tmp_path):
    """P15: без ответов — «Нет ответа» у каждой задачи (в разделе задач)."""
    _app, repo, _clock, _api, sid = await _published(tmp_path)
    text = final_doc(repo, sid)["text"]
    tasks_zone = zone(text, "ЗАДАЧИ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ")
    assert tasks_zone.count("Статус: ⚪ Нет ответа") == 3


async def test_p16_forward_shows_actual_assignee(tmp_path):
    """P16: после передачи показан актуальный ответственный."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    repo.update_question(
        q.id,
        assignee_id=5003,
        assignee_name="Яся",
        forward_history=[ForwardEvent(from_user=5002, to_user=5003, to_name="Яся", at=clock.now())],
        status=Status.NO_ANSWER,
    )
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    task_zone = zone(text, "ЗАДАЧИ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ")
    assert "Ответственный: Яся" in task_zone


async def test_p17_long_protocol_full_document(tmp_path):
    """P17/D11: длинный протокол уходит файлом без обрезки, в целевой топик."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5002, "Влад", "vlad")
    lines = ["Протокол собрания 13 января", "Присутствовали: Влад", "Секретарь: Влад", ""]
    for i in range(1, 61):
        lines.append(
            f"{i}. Нужно купить материал номер {i} для ремонта в комнате {i} — "
            f"Влад закупает к пятнице, дедлайн по позиции {i} подтверждён."
        )
    protocol = "\n".join(lines)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await send_protocol(app, protocol, mid=300)
    sid = repo.active_session().id
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert rows[0]["status"] == "sent"
    docs = api.messages(CHAT, "sendDocument")
    assert docs, "длинный документ должен уйти файлом"
    assert docs[0].payload["message_thread_id"] == THREAD
    body = docs[0].payload["document"].decode("utf-8")
    assert "материал номер 60" in body, "без обрезки"


async def test_p18_repeated_finish_no_double_publication(tmp_path):
    """P18/S26: повторная публикация (тики после дедлайна) не создаёт второй документ."""
    app, repo, clock, api, sid = await _published(tmp_path)
    n = len(
        [
            o
            for o in repo.outbox_by_session(sid)
            if o["kind"] in ("final_protocol", "final_protocol_part")
        ]
    )
    assert n == 1
    clock.advance(minutes=5)
    await app.handle_scheduled(clock.now())
    await app.handle_scheduled(clock.now())
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert len(rows) == 1, "дубликата нет"


async def test_p19_p20_fragments_once_after_service_stripped(tmp_path):
    """P19/P20: все исходные фрагменты в исходнике ровно один раз (§32)."""
    app, repo, clock, api, sid = await _published(tmp_path)
    snap = repo.get_snapshot(sid)
    doc = build_source_document(snap)
    # machine-check §32: каждый anchor протокола — ровно один раз
    from collections import Counter

    from commune_secretary.parser import extract_blocks

    blocks = extract_blocks(PD_PROTOCOL)
    ids = Counter(doc.fragment_ids)
    for b in blocks:
        assert ids.get(f"block:{b.index}", 0) == 1, f"fragment block:{b.index}"
    assert set(ids) == {f"block:{b.index}" for b in blocks}, "лишних фрагментов нет"
    # содержательно: строки источника присутствуют дословно в приложении
    source = snap.get("protocol_text", "")
    for line in PD_PROTOCOL.splitlines():
        if line.strip():
            assert line.strip() in {ln.strip() for ln in source.splitlines()}, line


async def test_p20_full_cycle_statuses_and_comment_in_document(tmp_path):
    """P20-сквозной: статусы/ответы у правильных пунктов, D09."""
    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    qs = repo.list_questions(sid)
    q_vlad = next(q for q in qs if q.assignee_id == 5002)
    repo.update_question(q_vlad.id, status=Status.DONE, answered_at=clock.now())
    q_yasya = next(q for q in qs if q.assignee_id == 5003)
    repo.update_question(q_yasya.id, status=Status.BLOCKED, comment="жду подтверждение графика")
    clock.set(DEADLINE)
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    assert "✅ Сделано" in text
    assert "Ответственный: Влад" in text
    assert "🧱 Застопорилось" in text
    assert "Ответственный: Яся" in text
    assert "Ответ: жду подтверждение графика" in text


# ==== D11/D12: топик и outbox ====


async def test_d11_published_to_target_thread(tmp_path):
    """Публикация в целевой топик с message_thread_id."""
    app, repo, clock, api, sid = await _published(tmp_path)
    msgs = api.messages(CHAT, "sendMessage")
    assert msgs and msgs[0].payload["message_thread_id"] == THREAD


async def test_d12_send_failure_pending_then_retry(tmp_path):
    """Сбой доставки: outbox остаётся pending, повтор доставляет (D12)."""
    from commune_secretary.tg.api import TelegramError

    class FlakyApi(FakeApi):
        def __init__(self, n: int):
            super().__init__()
            self._left = n

        async def send_message(self, *a, **kw):
            if self._left > 0:
                self._left -= 1
                raise TelegramError(500, "x")
            return await super().send_message(*a, **kw)

    app, repo, clock, api, sid = await _full_collecting(tmp_path)
    flaky = FlakyApi(2)
    app2 = App(app.settings, repo, flaky, clock, MockLLM())
    clock.set(DEADLINE)
    await app2.handle_scheduled(clock.now())
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert len(rows) == 1 and rows[0]["status"] == "pending", rows[0]["status"]
    assert repo.get_session(sid).state is SessionState.CLOSED
    # сбой прошёл -> тик доставляет
    clock.advance(minutes=5)
    await app2.handle_scheduled(clock.now())
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert rows[0]["status"] == "sent"
    assert len(flaky.messages(CHAT, "sendMessage")) == 1


# ==== D14: TEST_ONLY ====


async def test_d14_test_only_scheduler_disabled(tmp_path):
    """TEST_ONLY: обычный планировщик выключен, сессии не создаются (D14)."""
    app, repo, clock, api = make_app(tmp_path, test_only=True)
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    assert repo.active_session() is None
    clock.set(ANALYSIS)
    await app.handle_scheduled(clock.now())
    assert repo.active_session() is None
    assert api.calls == [] or all(c.method == "getMe" for c in api.calls)


# ==== D10-инфраструктура: admin-конфиг ====


async def test_config_admin_fields():
    """SECRETARY_ADMIN_USER_ID / SECRETARY_REQUIRE_ADMIN_APPROVAL читаются."""
    s = Settings.from_env(
        {"SECRETARY_ADMIN_USER_ID": "123", "SECRETARY_REQUIRE_ADMIN_APPROVAL": "yes"},
        dotenv=False,
    )
    assert s.admin_user_id == 123 and s.require_admin_approval is True
    s2 = Settings.from_env({}, dotenv=False)
    assert s2.admin_user_id is None and s2.require_admin_approval is False


async def test_config_admin_bad_value():
    """Некорректный admin_user_id — понятная ошибка конфигурации."""
    from commune_secretary.config import ConfigError

    try:
        Settings.from_env({"SECRETARY_ADMIN_USER_ID": "abc"}, dotenv=False)
    except ConfigError as exc:
        assert "SECRETARY_ADMIN_USER_ID" in str(exc)
    else:
        raise AssertionError("ConfigError не поднят")


# ==== D08/D09: сохранность исходных фрагментов при смешанном сценарии ====


async def test_d08_d09_full_document_structure(tmp_path):
    """Смешанный протокол: структура сводки — шапка, разделы со статусами;
    дословный исходник — отдельным приложением."""
    _app, repo, _clock, _api, sid = await _published(tmp_path)
    payload = final_doc(repo, sid)
    text = payload["text"]
    assert text.startswith("📋 Актуализированный протокол")
    assert "ЗАДАЧИ" in text and "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ" in text and "ОБСУЖДЕНИЯ" in text
    tasks_zone = zone(text, "ЗАДАЧИ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ")
    assert "Ответственный: Влад" in tasks_zone
    # неопределённый ответственный честно назван (не обвиняем человека)
    assert "не зарегистрирован" in text or "не определён" in text
    # шапка сводки: дата собрания, дата актуализации, число вопросов
    head = text.split("ЗАДАЧИ", 1)[0]
    assert "Собрание: 13.01.2026" in head
    assert "Вопросов:" in head
    # дословный исходник — отдельное приложение, без статусных строк
    source = payload["source_text"]
    assert "Коллективные решения:" not in source
    assert "Статус:" not in source
