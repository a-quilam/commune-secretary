"""Группа F: полные сценарии недели (без Telegram и реального LLM).

F1 нормальная неделя; F2 цепочка переадресаций; F3 неполные ответы;
F4 аварийная неделя (поздний протокол, отказ LLM, дубли update, перезапуск);
F5 неделя без протокола; F6 дополнения к протоколу при публикации.
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.app import App
from commune_secretary.clock import msk
from commune_secretary.config import Settings
from commune_secretary.domain import Status
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, FakeClock, make_callback_update, make_message, mk_member

CHAT = -1002000
THREAD = 55

PROTOCOL = """ПРОТОКОЛ собрания (вторник)

Присутствовали: Ян, Влад, Яся, Марк
Секретарь: Ян

1. Домофон. Влад купил защёлку, установить планирует в воскресенье.

2. Серия постов про коммунаров для канала. Яся обещала написать первый пост.

3. Кран на кухне капает. Марк сказал, что поменяет прокладку на неделе.

4. Гости из Питера в пятницу, человек 10: пускаем их в Подвал или нет?
   Голосуем?

5. Надо купить новый коврик в прихожую, кто займётся?
"""


def make_app(
    tmp_path, now: datetime, llm=None, admin_user_id: int | None = None
) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(now)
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
        admin_user_id=admin_user_id,
    )
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, llm or MockLLM())
    return app, repo, clock, api


def register(app: App, uid: int, name: str, uname: str | None = None) -> None:
    """Регистрация участника репозиторием (как /start)."""
    app.repo.upsert_member(mk_member(uid, name, uname), datetime.now(tz=UTC))


async def send_protocol(app: App, text: str, mid: int = 101) -> None:
    upd = make_message(text, user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=mid)
    app.api.push_update(upd)
    await app.handle_update(upd)


async def press(app: App, repo: Repo, user: int, data: str, update_id: int) -> str | None:
    """Нажать кнопку от имени пользователя, вернуть alert (если был)."""
    mid = repo.get_ui_state(user)["message_id"]
    cb = make_callback_update(data, user_id=user, chat_id=user, message_id=mid, update_id=update_id)
    app.api.push_update(cb)
    await app.handle_update(cb)
    answers = [c for c in app.api.calls if c.method == "answerCallbackQuery"]
    return answers[-1].payload.get("text") if answers else None


def status_code_of(q) -> str:
    from commune_secretary.domain import CODE_OF

    return CODE_OF[q.status]


async def answer_all(app: App, repo: Repo, uid: int, update_id_base: int) -> None:
    mine = [
        q
        for q in repo.list_questions(repo.active_session().id)
        if q.assignee_id == uid and q.category.value == "task" and not q.not_task
    ]
    for i, q in enumerate(mine):
        q = repo.get_question(q.id)
        codes = ["d", "i", "u", "b", "r"]
        await press(
            app, repo, uid, f"q{q.id}:{q.version}:st:{codes[i % len(codes)]}", update_id_base + i
        )


def final_doc(repo: Repo, session_id: int) -> dict:
    rows = [
        o
        for o in repo.outbox_by_session(session_id)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert rows, "финальный протокол не поставлен в outbox"
    return rows[0]["payload"]


# ==== F1: нормальная неделя ====


async def test_f1_normal_week_full_cycle(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 21, 0))
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    register(app, 5004, "Марк", "mark")

    clock.set(msk(2026, 1, 6, 22, 0, 5))
    await app.handle_scheduled(clock.now())
    session = repo.active_session()
    assert session is not None and session.state.value == "awaiting_protocol"

    clock.advance(minutes=40)
    await send_protocol(app, PROTOCOL)
    assert repo.list_protocol_messages(session.id), "протокол не сохранён"

    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    questions = repo.list_questions(session.id)
    assert len(questions) == 5
    tasks = [q for q in questions if q.category.value == "task"]
    assert len(tasks) == 4
    polls = repo.list_poll_delivery(session.id)
    assert sum(1 for p in polls if p["status"] == "sent") == 3

    await answer_all(app, repo, 5002, 60000)
    await answer_all(app, repo, 5003, 61000)
    await answer_all(app, repo, 5004, 62000)

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    session = repo.get_session(session.id)
    assert session.state.value == "closed"
    assert session.published_at is not None
    assert repo.get_snapshot(session.id) is not None

    doc = final_doc(repo, session.id)
    text = doc["text"]
    # сводка: статусы/ответственные в блоках вопросов
    assert "Статус: ✅ Сделано" in text
    assert "Ответственный: Влад" in text
    assert "Статус: ⚪ Нет ответа" in text  # коврик никому не назначен
    assert "Ответственный: не определён" in text
    # дословный исходник — отдельным приложением
    assert "1. Домофон" in doc["source_text"], "исходный текст сохранён дословно"
    assert "Присутствовали: Ян, Влад, Яся, Марк" in doc["source_text"]
    # напоминание не отправлялось (протокол был)
    reminders = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Пришлите протокол" in c.payload.get("text", "")
    ]
    assert reminders == []


async def test_f1_protocol_text_preserved_line_by_line(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=10)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    assert repo.get_session(sid).state.value == "closed"
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    # Дословный исходник — ОТДЕЛЬНОЕ приложение (source_text), не сводка:
    # сводка переформулирует пункты короткими заголовками, поэтому строки
    # протокола сверяются по приложению.
    import re

    num_mark = re.compile(r"^\s*\d{1,3}[.)]\s+")

    def norm(line: str) -> str:
        return num_mark.sub("", line.strip())

    src_lines = {norm(ln) for ln in rows[0]["payload"]["source_text"].splitlines() if ln.strip()}
    for line in PROTOCOL.splitlines():
        if line.strip():
            assert norm(line) in src_lines, f"потеряна строка протокола: {line!r}"


# ==== F2: цепочка переадресаций ====


async def test_f2_forward_chain_a_b_c(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    register(app, 5004, "Марк", "mark")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=10)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)

    # Влад -> Яся -> Марк, затем Марк отвечает
    # (fw открывает список участников, to — сама передача)
    await press(app, repo, 5002, f"q{q.id}:{q.version}:fw:0", 70010)
    await press(app, repo, 5002, f"q{q.id}:{q.version}:to:5003", 70011)
    q2 = repo.get_question(q.id)
    assert q2.assignee_id == 5003 and q2.status == Status.NO_ANSWER
    await press(app, repo, 5003, f"q{q.id}:{q2.version}:fw:0", 70012)
    await press(app, repo, 5003, f"q{q.id}:{q2.version}:to:5004", 70013)
    q3 = repo.get_question(q.id)
    assert q3.assignee_id == 5004 and len(q3.forward_history) == 2
    # циклическая передача A -> B -> A разрешена
    await press(app, repo, 5004, f"q{q.id}:{q3.version}:fw:0", 70014)
    await press(app, repo, 5004, f"q{q.id}:{q3.version}:to:5002", 70015)
    q4 = repo.get_question(q.id)
    assert q4.assignee_id == 5002  # вернулся Владу, ничего не заблокировано
    await press(app, repo, 5002, f"q{q.id}:{q4.version}:st:d", 70016)

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    assert "Статус: ✅ Сделано" in text
    assert "Ответственный: Влад" in text


async def test_f2_old_buttons_do_not_change_forwarded_question(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=10)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    old_cb = f"q{q.id}:{q.version}:st:d"
    # передача Ясе (fw — список, to — передача)
    await press(app, repo, 5002, f"q{q.id}:{q.version}:fw:0", 70020)
    await press(app, repo, 5002, f"q{q.id}:{q.version}:to:5003", 70021)
    q_fwd = repo.get_question(q.id)
    assert q_fwd.assignee_id == 5003
    # старая кнопка Влада (старая версия) после передачи не меняет вопрос
    alert = await press(app, repo, 5002, old_cb, 70022)
    q_after = repo.get_question(q.id)
    assert q_after.assignee_id == 5003, "старая кнопка изменила вопрос"
    assert alert is not None


# ==== F3: неполные ответы ====


async def test_f3_partial_answers_last_addressee_shown(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    for uid, name, uname in [(5001, "Ян", "yan"), (5002, "Влад", "vlad"), (5003, "Яся", "yasya")]:
        register(app, uid, name, uname)
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=10)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    # Влад отвечает, Яся молчит
    await answer_all(app, repo, 5002, 71000)
    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    tasks_zone = text.split("ЗАДАЧИ", 1)[1].split("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", 1)[0]
    assert "Ответственный: Яся" in tasks_zone
    assert "Статус: ⚪ Нет ответа" in tasks_zone
    assert "Статус: ✅ Сделано" in text
    # Яся получила опрос и не ответила — это названо отдельно
    assert "Получили опрос и не ответили" in text


async def test_f3_not_task_question_excluded_from_queue(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=10)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    # nt открывает UI-07 (выбор категории), nc применяет «не задача»
    await press(app, repo, 5002, f"q{q.id}:{q.version}:nt", 72000)
    q_v = repo.get_question(q.id)
    await press(app, repo, 5002, f"q{q.id}:{q_v.version}:nc:d", 72001)
    q2 = repo.get_question(q.id)
    assert q2.not_task is True
    assert q2.category.value in ("decision", "discussion")
    assert q2.status.value in ("needs_decision", "discussion")
    assert q2.status != Status.NO_ANSWER

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    text = final_doc(repo, sid)["text"]
    assert (
        "Нет ответа" not in text.split("Серия постов")[1].split("\n")[0:2][0]
        if "Серия постов" in text
        else True
    )


# ==== F4: аварийная неделя ====


async def test_f4_late_protocol_llm_failure_duplicates_restart(tmp_path) -> None:
    import httpx

    from commune_secretary.llm.openai_compat import OpenAICompatLLM

    def broken_handler(request):  # всегда сетевая ошибка
        raise httpx.ConnectError("llm host down")

    llm = OpenAICompatLLM(
        "http://llm.invalid/v1",
        "key",
        "model-x",
        http=httpx.AsyncClient(transport=httpx.MockTransport(broken_handler)),
    )
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5), llm=llm)
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")

    clock.set(msk(2026, 1, 6, 22, 0, 5))
    await app.handle_scheduled(clock.now())
    # среда 06:00: напоминание, протокола нет
    clock.set(msk(2026, 1, 7, 6, 0, 0))
    await app.handle_scheduled(clock.now())
    reminders = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Пришлите протокол" in c.payload.get("text", "")
    ]
    assert len(reminders) == 1
    # дубликат того же update не должен ничего менять
    upd = make_message("ок", user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=90)
    api.push_update(upd)
    await app.handle_update(upd)
    await app.handle_update(upd)  # повтор
    clock.set(msk(2026, 1, 13, 10, 0, 0))
    # поздний протокол в 10:00 (до дедлайна, после 12:00? нет — до 12:00)
    clock.advance(minutes=30)  # 10:30
    await send_protocol(app, PROTOCOL, mid=102)
    # дубликат протокола (тот же message_id) — не должен плодить вопросы
    await app.handle_update(
        api.calls
        and make_message(PROTOCOL, user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=102)
    )

    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())  # tick глотает отказ, журналирует
    sid_row = repo.find_session_by_cycle(compute_start(clock))
    questions = repo.list_questions(sid_row.id)
    assert questions == [], "опросы не созданы: LLM отказал, успеха нет"
    assert sid_row.llm_mode == "analysis_failed", "отказ LLM журналирован"
    assert not repo.get_session(sid_row.id).analysis_done

    # повтор /опроса не уходит: тик НЕ повторяет анализ автоматически
    clock.set(msk(2026, 1, 13, 12, 30, 0))
    await app.handle_scheduled(clock.now())  # не бросает: тик пропускает анализ
    assert repo.get_session(sid_row.id).analysis_done is False
    assert repo.list_questions(sid_row.id) == []

    # явный повтор: новый протокол (правка кандидата) сбрасывает отказ
    clock.set(msk(2026, 1, 13, 12, 40, 0))
    await send_protocol(app, PROTOCOL, mid=110)
    sid_row = repo.find_session_by_cycle(compute_start(clock))
    assert sid_row.llm_mode == "analysis_failed" or sid_row.analysis_done

    # перезапуск приложения посреди сбоя: сессия жива, вопросов нет
    app2, repo2, clock2, api2 = make_app(tmp_path, clock.now())
    assert repo2.active_session() is not None
    assert repo2.list_questions(sid_row.id) == [], "опросы не создавались без анализа"


def compute_start(clock: FakeClock):
    from commune_secretary.clock import compute_cycle

    return compute_cycle(clock.now()).start


async def test_f4_deadline_snapshot_created_once(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())  # старт сессии в 22:00
    clock.advance(minutes=10)
    await send_protocol(app, PROTOCOL)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    await app.handle_scheduled(clock.now())  # повторный tick
    await app.handle_scheduled(clock.now())
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert len(rows) == 1, "снимок/документ продублирован"
    snaps = repo.conn.execute("SELECT count(*) c FROM snapshots").fetchone()
    assert snaps["c"] == 1


# ==== F5: неделя без протокола ====


async def test_f5_no_protocol_week(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    assert repo.active_session().state.value == "awaiting_protocol"
    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    s = repo.active_session() or repo.find_session_by_cycle(compute_start(clock))
    s = repo.get_session(s.id)
    assert s.state.value == "closed_no_protocol"
    notices = [
        c for c in api.messages(CHAT, "sendMessage") if "не поступил" in c.payload.get("text", "")
    ]
    assert len(notices) == 1
    assert repo.list_questions(s.id) == []
    # следующий цикл начинается в 22:00 и независим от предыдущего
    clock.set(msk(2026, 1, 13, 22, 0, 5))
    await app.handle_scheduled(clock.now())
    s2 = repo.active_session()
    assert s2 is not None and s2.id != s.id
    clock.advance(minutes=5)
    await send_protocol(app, PROTOCOL, mid=201)
    clock.set(msk(2026, 1, 20, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    assert len(repo.list_questions(s2.id)) == 5, "новый цикл независим от старого"


# ==== F6: дополнения к протоколу ====


# Дополнение-«маркер»: короткое, с явным «дополнение к протоколу» (score < 0.5)
SUPPLEMENT_MARKED = "Дополнение к протоколу: 6. Нужно покрасить забор в прихожей до конца недели — Ян вызывает маляра."

# Дополнение-«фрагмент»: похож на протокол (score >= 0.5), без слов «дополн/добав»
SUPPLEMENT_SCORED = """Итоги внеочередного обсуждения лестничной площадки.
Присутствовали: Ян, Влад, Марк.
1. Нужно купить краску для лестницы — Влад закупает на выходных.
2. Надо согласовать время ремонта с соседями сверху — Марк договаривается в четверг.
3. Нужно обновить расписание дежурств на месяц — Ян составляет к пятнице.
"""

# «Ранний» фрагмент до основного протокола: с маркером, но после-основного правила не проходит
EARLY_MARKED = (
    "Добавляю к вчерашнему обсуждению: 7. Нужно повесить зеркала в ванной — Влад вешает в субботу."
)


async def test_f6_all_messages_published_in_corpus(tmp_path) -> None:
    """ВСЕ сообщения людей попадают в недельный корпус и в документ дословно.

    Архитектура корпуса: нет «основного протокола» и «дополнений» — собраны
    все сообщения топика (протокол, дополнения, короткие реплики), анализ и
    публикация идут по всему корпусу, ни одно сообщение не отбрасывается.
    """
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    register(app, 5003, "Яся", "yasya")
    register(app, 5004, "Марк", "mark")
    await app.handle_scheduled(clock.now())

    clock.advance(minutes=30)  # вт 22:30
    await send_protocol(app, EARLY_MARKED, mid=100)
    clock.advance(minutes=30)  # вт 23:00
    await send_protocol(app, PROTOCOL, mid=101)
    clock.set(msk(2026, 1, 7, 10, 0))  # ср 10:00 — дополнения
    await send_protocol(app, SUPPLEMENT_MARKED, mid=102)
    await send_protocol(app, SUPPLEMENT_SCORED, mid=103)

    sid = repo.active_session().id
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    # корпус — все 4 сообщения (ни одно не отброшено, в хронологическом порядке)
    corpus = repo.get_snapshot(sid)  # снимка ещё нет — читаем напрямую
    assert corpus is None
    msgs = repo.list_chronological_messages(sid)
    assert [m["message_id"] for m in msgs] == [100, 101, 102, 103]
    # вопросы создаются по всему корпусу (мок разбирает все содержательные блоки)
    questions = repo.list_questions(sid)
    assert questions, "анализ корпуса создал вопросы"

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    session = repo.get_session(sid)
    assert session.state.value == "closed" and session.published_at is not None

    snap = repo.get_snapshot(sid)
    assert snap["corpus"]["message_ids"] == [100, 101, 102, 103], (
        "снимок содержит ВСЕ сообщения корпуса"
    )
    # исходный текст корпуса = конкатенация текстов всех сообщений
    assert "Добавляю к вчерашнему" in snap["protocol_text"], "раннее сообщение сохранено"
    assert "Нужно покрасить забор в прихожей" in snap["protocol_text"]
    assert "лестничной площадки" in snap["protocol_text"]
    assert "1. Домофон" in snap["protocol_text"]

    text = final_doc(repo, sid)["text"]
    # документ содержит строки всех сообщений (перенумерация маркеров разрешена)
    import re

    num_mark = re.compile(r"^\s*\d{1,3}[.)]\s+")

    def norm(line: str) -> str:
        return num_mark.sub("", line.strip())

    doc = final_doc(repo, sid)
    doc_lines = {norm(ln) for ln in doc["source_text"].splitlines() if ln.strip()}
    for src in (EARLY_MARKED, PROTOCOL, SUPPLEMENT_MARKED, SUPPLEMENT_SCORED):
        for line in src.splitlines():
            if line.strip():
                assert norm(line) in doc_lines, f"потеряна строка: {line!r}"
    assert "Актуализированный протокол" in text, "сводка отдельно от исходника"
    reminders = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Пришлите протокол" in c.payload.get("text", "")
    ]
    assert reminders == [], "протокол был — напоминание не нужно"


async def test_f6_two_documents_in_one_week_corpus(tmp_path) -> None:
    """Два разных собрания в недельном корпусе сохраняются оба, без выбора одного."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_protocol(app, PROTOCOL, mid=101)
    clock.advance(minutes=30)
    second = "СОБРАНИЕ 07.01.26\n\n1. Нужно купить лампы — Ян покупает к пятнице.\n"
    await send_protocol(app, second, mid=102)

    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    assert repo.list_questions(sid), "анализ корпуса по обоим собраниям"

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    snap = repo.get_snapshot(sid)
    assert snap["corpus"]["message_ids"] == [101, 102], "оба собрания в корпусе"
    assert "СОБРАНИЕ 07.01.26" in snap["protocol_text"]
    assert "1. Домофон" in snap["protocol_text"]
    doc = final_doc(repo, sid)
    source = doc["source_text"]
    assert "СОБРАНИЕ 07.01.26" in source, "оба собрания дословно в исходнике"
    assert "1. Домофон" in source
    assert "Актуализированный протокол" in doc["text"]
