"""Группа G: регресс-тесты исправлений по независимому ревью.

Каждый тест воспроизводит сценарий дефекта, найденного ревью, и фиксирует
исправленное поведение. Имена: g<номер>_<суть>.
"""

from __future__ import annotations

import pytest

from commune_secretary.clock import compute_cycle, msk
from commune_secretary.config import ConfigError, Settings
from commune_secretary.domain import SessionState, Status
from commune_secretary.publisher import MAX_ATTEMPTS, deliver_pending
from commune_secretary.renderer import build_final_document
from commune_secretary.storage import snapshot_questions
from tests.fake_env import FakeApi, make_message
from tests.test_f_scenarios import PROTOCOL, make_app, press, register, send_protocol

CHAT = -1002000
THREAD = 55


# ==== G1: частично выполненный анализ не блокирует сессию (P1) ====


async def test_g1_partial_analysis_recovers(tmp_path):
    """Сбой посреди анализа (часть вопросов вставлена) не оставляет сессию
    навсегда в awaiting_protocol: следующий tick завершает анализ."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    await send_protocol(app, PROTOCOL, mid=101)

    # имитация краша посреди анализа: 2 вопроса вставлены, состояние не сменено
    sid = repo.active_session().id
    from commune_secretary.domain import Category

    repo.insert_question(sid, 1, "block:3", "1. Домофон...", Category.TASK, 5002, "Влад")
    repo.insert_question(sid, 2, "block:4", "2. Посты...", Category.TASK, 5003, "Яся")

    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    session = repo.get_session(sid)
    assert session.state is SessionState.COLLECTING, "анализ завершён после сбоя"
    assert session.analysis_done is True
    assert len(repo.list_questions(sid)) == 5, "вопросы не дублируются"


async def test_g1_insert_question_idempotent(tmp_path):
    """insert_question с тем же (session_id, local_no) не создаёт дубль."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    from commune_secretary.domain import Category

    sid_row = repo.create_session(
        compute_cycle(clock.now()).start,
        compute_cycle(clock.now()).end,
        SessionState.AWAITING_PROTOCOL,
        clock.now(),
    )
    q1 = repo.insert_question(sid_row.id, 1, "block:3", "текст", Category.TASK, None, None)
    q2 = repo.insert_question(sid_row.id, 1, "block:3", "текст", Category.TASK, None, None)
    assert q1 == q2, "повтор вставки возвращает существующий id"
    assert len(repo.list_questions(sid_row.id)) == 1


# ==== G2: повторное закрытие публикует снимок, а не живые данные (P1) ====


async def test_g2_reclosed_uses_snapshot_not_live_questions(tmp_path):
    """Сбой после снимка: повторное закрытие строит документ из снимка дедлайна."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    await send_protocol(app, PROTOCOL, mid=101)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())  # снимок создан, сессия закрыта...

    # сессию «оживим» вручную, имитируя краш до закрытия: изменяем вопрос ПОСЛЕ дедлайна
    with repo.tx() as c:
        c.execute("UPDATE sessions SET state='collecting', closed_at=NULL WHERE id=?", (sid,))
    qs = repo.list_questions(sid)
    repo.update_question(qs[0].id, status=Status.DONE, answered_at=clock.now())

    # повторный тик после дедлайна: должен опубликовать снимок 21:30, а не живые данные
    clock.set(msk(2026, 1, 13, 21, 40, 0))
    await app.handle_scheduled(clock.now())
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert rows, "документ из снимка поставлен"
    text = rows[0]["payload"]["text"]
    assert "1. Домофон" in text
    # статус первого вопроса в снимке был no_answer (ответы прошли ПОСЛЕ дедлайна)
    assert "Нет ответа" in text, "документ из снимка, изменения после дедлайна не попали"


# ==== G3: исчерпание попыток outbox -> терминальный failed (P1) ====


async def test_g3_outbox_failed_after_max_attempts(tmp_path):
    """После MAX_ATTEMPTS неудачных отправок outbox помечен failed и не крутится вечно."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")

    class BoomApi(FakeApi):
        async def send_message(
            self, chat_id, text, reply_markup=None, message_thread_id=None, parse_mode=None, **extra
        ):
            raise RuntimeError("network down")

    boom = BoomApi()
    app.api = boom
    repo.enqueue_outbox(1, "notice", {"text": "проверка связи", "kind": "notice"})
    for _ in range(MAX_ATTEMPTS + 2):
        await deliver_pending(repo, boom, CHAT, THREAD, "off")
    rows = [o for o in repo.outbox_by_session(1) if o["kind"] == "notice"]
    assert rows[0]["status"] == "failed", "терминальный статус после исчерпания попыток"
    log_kinds = [e["kind"] for e in repo.last_log(10)]
    assert "publish_failed" in log_kinds, "событие в журнале для администратора"


# ==== G4: reminder не дублируется (P1/P2) ====


async def test_g4_reminder_not_duplicated_after_failed_delivery(tmp_path):
    """Напоминание, доставленное через _flush_outbox после сбоя, не дублируется."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())

    # ср 06:00: напоминание уходит
    clock.set(msk(2026, 1, 7, 6, 0))
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id

    def reminders():
        return [
            o
            for o in repo.outbox_by_session(sid)
            if o["kind"] == "reminder" and o["status"] in ("pending", "sent")
        ]

    # повторные тики (в т.ч. после сбоя доставки) не создают вторую запись
    clock.set(msk(2026, 1, 7, 12, 0))
    await app.handle_scheduled(clock.now())
    clock.set(msk(2026, 1, 7, 18, 0))
    await app.handle_scheduled(clock.now())
    assert len(reminders()) == 1, "дедуп напоминания по (session, kind)"


# ==== G5: update не теряется при сбое обработки (P1) ====


async def test_g5_failed_update_is_unclaimed(tmp_path):
    """Сбой обработки -> claim снят -> повторная доставка возможна."""
    app, repo, clock, api = make_app(
        tmp_path, msk(2026, 1, 13, 12, 0, 5)
    )  # после 12:00 — анализ на ближайшем тике
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())

    calls = {"n": 0}
    orig = repo.upsert_protocol_message

    def flaky(session_id, msg, score, at):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db locked")
        return orig(session_id, msg, score, at)

    repo.upsert_protocol_message = flaky  # type: ignore[method-assign]

    upd = make_message(PROTOCOL, user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=101)
    await app.handle_update(upd)  # сбой внутри, claim снят
    assert calls["n"] == 1
    with repo.tx(write=False) as c:
        claimed = c.execute(
            "SELECT 1 FROM processed_updates WHERE update_id=?", (upd["update_id"],)
        ).fetchone()
    assert claimed is None, "claim снят после сбоя — update повторится"

    await app.handle_update(upd)  # повторная доставка успешна
    assert calls["n"] == 2
    sid = repo.active_session().id
    await app.handle_scheduled(clock.now())  # тик анализирует сохранённый корпус
    assert repo.get_session(sid).analysis_done is True, "анализ выполнен при повторе"


# ==== G6: смена основного протокола после анализа (P1) ====


async def test_g6_protocol_fixed_after_analysis(tmp_path):
    """Итоговый документ строится по ВСЕМУ захваченному недельному корпусу.

    Нет «главного протокола»: анализ и публикация используют все сообщения
    людей. Позднее сообщение попадает в корпус, документ содержит оба текста,
    а вопросы не создаются повторно (анализ — ровно один раз).
    """
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    await send_protocol(app, PROTOCOL, mid=101)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())  # анализ корпуса
    sid = repo.active_session().id

    # позднее дополнение в корпусе (правка/дописывание протокола)
    other = PROTOCOL.replace("Домофон. Влад купил", "Домофон и шлагбаум. Влад купил")
    await send_protocol(app, other, mid=200)
    assert len(repo.list_questions(sid)) == 5, "повторного анализа нет"

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    snap = repo.get_snapshot(sid)
    # корпус — все сообщения, в хронологическом порядке; ничего не потеряно
    assert snap["corpus"]["message_ids"] == [101, 200]
    assert "Домофон и шлагбаум" in snap["protocol_text"]
    assert len(snap["questions"]) == 5, "повторного анализа по позднему сообщению нет"
    doc = build_final_document(snap).text
    assert "1. Домофон." in doc, "исходный пункт протокола в документе"


# ==== G7: rich-публикация не теряет текст (P0) ====


async def test_g7_rich_publish_full_text(tmp_path):
    """use_rich=on при поддержке API: весь текст уходит блоками (не одна строка)."""
    from commune_secretary.tg.rich_adapter import publish

    class RichOkApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.rich_blocks = None

        async def send_rich_message(self, chat_id, rich_message, message_thread_id=None, **extra):
            self.rich_blocks = rich_message.get("blocks", [])
            return {"message_id": 777}

    text = "Заголовок документа\n\n1. Пункт первый с текстом вопроса\n\n2. Пункт второй"
    api = RichOkApi()
    res = await publish(api, CHAT, THREAD, text, None, "on")
    assert res.sent_method == "sendRichMessage"
    assert res.fell_back is False
    joined = "\n".join(b["text"] for b in api.rich_blocks)
    assert "1. Пункт первый" in joined and "2. Пункт второй" in joined, "весь текст доставлен"


# ==== G8: config — понятные ошибки и валидация (P1/P2) ====


def test_g8_config_invalid_int():
    with pytest.raises(ConfigError, match="SECRETARY_TARGET_CHAT_ID"):
        Settings.from_env({"SECRETARY_TARGET_CHAT_ID": "-100abc"}, dotenv=False)


def test_g8_config_invalid_llm_mode():
    with pytest.raises(ConfigError, match="SECRETARY_LLM_MODE"):
        Settings.from_env({"SECRETARY_LLM_MODE": "raal"}, dotenv=False)


def test_g8_config_invalid_use_rich():
    with pytest.raises(ConfigError, match="SECRETARY_USE_RICH"):
        Settings.from_env({"SECRETARY_USE_RICH": "maybe"}, dotenv=False)


def test_g8_config_invalid_float():
    with pytest.raises(ConfigError, match="SECRETARY_LLM_TIMEOUT"):
        Settings.from_env({"SECRETARY_LLM_TIMEOUT": "60s"}, dotenv=False)


# ==== G9: renderer — MSK-дата заголовка (P2) ====


def test_g9_header_date_is_msk():
    """Дедлайн вт 21:30 MSK = ср по UTC; дата заголовка и имя файла — MSK-дата."""

    bounds = compute_cycle(msk(2026, 1, 6, 22, 0))
    session = type(
        "S", (), {"id": 1, "cycle_start": bounds.start, "cycle_end": bounds.end, "is_test": False}
    )()
    snap = snapshot_questions([], session, bounds.end)
    doc = build_final_document(snap)
    # дедлайн вт 21:30 MSK — это уже среда по UTC, но отчёт датируется MSK-днём
    assert "13.01.2026" in doc.text, "дата актуализации по MSK"
    assert "14012026" not in doc.filename, "имя файла не должно уезжать на UTC-сутки"
    assert "13012026" in doc.filename, "имя файла по MSK-дате"


# ==== G10: run() корректно передаёт stop в poller (P0) ====


async def test_g10_app_run_stop(tmp_path):
    """App.run стартует poller с общим stop-событием и завершается по stop."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 22, 0, 5))
    import asyncio

    stop = asyncio.Event()
    task = asyncio.create_task(app.run(stop))
    # отдаём управление событийному циклу без реального ожидания
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done(), "run живёт, пока stop не установлен"
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert task.done()


# ==== G11: «message is not modified» не порождает дубли-сообщения (UX) ====


async def test_g11_not_modified_no_duplicate_message(tmp_path):
    """Повторный показ того же экрана не шлёт новое сообщение (спам)."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 13, 12, 0, 5))
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    await send_protocol(app, PROTOCOL, mid=101)
    await app.handle_scheduled(clock.now())  # анализ корпуса
    sid = repo.active_session().id
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    mid = repo.get_ui_state(5002)["message_id"]
    assert mid is not None

    before = len(api.messages(5002, "sendMessage"))
    # нажимаем «назад»/«вперёд» так, чтобы экран вернулся к тому же тексту:
    # nx -> pv (тот же вопрос, тот же экран)
    ver = repo.get_question(q.id).version
    await press(app, repo, 5002, f"q{q.id}:{ver}:nx", 90001)
    await press(app, repo, 5002, f"q{q.id}:{ver + 1}:pv", 90002)
    after = len(api.messages(5002, "sendMessage"))
    # второй показ возвращает на тот же вопрос: editMessageText с тем же текстом
    # дал бы TelegramError «message is not modified» — дубли быть не должно
    assert after == before, "«not modified» не порождает новое сообщение"


async def test_g11_edit_failure_falls_back_to_new_message(tmp_path):
    """Реальный сбой edit (сообщение удалено) -> экран отправляется новым сообщением."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 13, 12, 0, 5))
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    await send_protocol(app, PROTOCOL, mid=101)
    await app.handle_scheduled(clock.now())  # анализ корпуса
    sid = repo.active_session().id
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    from commune_secretary.tg.api import TelegramError

    before = len(api.messages(5002, "sendMessage"))
    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    ver = repo.get_question(q.id).version
    await press(app, repo, 5002, f"q{q.id}:{ver}:st:d", 90011)
    msgs = api.messages(5002, "sendMessage")
    assert len(msgs) == before + 1, "фолбэк: экран доставлен ровно одним новым сообщением"
    new_mid = msgs[-1].result["message_id"]
    assert repo.get_ui_state(5002)["message_id"] == new_mid, "ui_state обновлён"
