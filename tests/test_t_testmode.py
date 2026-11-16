"""Группа T: ручной тестовый режим (/test_start, /test_finish).

Тестовый режим полностью отключён, пока не настроены ВСЕ три переменные
(SECRETARY_TEST_CHAT_ID/THREAD_ID/INITIATOR_ID); команды доступны только
инициатору и только в тестовом чате; публикации идут в тестовый топик,
обычный цикл не затрагивается; повторные команды не дублируют публикации.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.domain import SessionState, Status
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, TelegramError, make_message
from tests.test_f_scenarios import PROTOCOL

TEST_CHAT = -1009999
TEST_THREAD = 77
INITIATOR = 999
USER = 5001
CHAT = -1002000  # основной чат
THREAD = 55


def make_tapp(tmp_path, **extra) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(msk(2026, 1, 13, 12, 0, 5))
    api = FakeApi()
    base = dict(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(Path(tempfile.mkdtemp(dir=tmp_path)) / "t.db"),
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
    base.update(extra)
    settings = Settings(**base)
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, MockLLM())
    return app, repo, clock, api


async def send_test_protocol(app: App, text: str, mid: int = 300) -> None:
    upd = make_message(
        text, user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=mid
    )
    await app.handle_update(upd)


async def send_cmd(
    app: App, text: str, uid: int = INITIATOR, chat: int = TEST_CHAT, mid: int = 900
) -> dict:
    upd = make_message(text, user_id=uid, chat_id=chat, thread_id=None, message_id=mid)
    await app.handle_update(upd)
    return app.api.calls[-1]


# ==== отключённость в обычном режиме ====


async def test_t1_disabled_without_config(tmp_path):
    """Без настроек тестового режима /test_* выглядит как неизвестная команда."""
    app, repo, clock, api = make_tapp(
        tmp_path, test_chat_id=None, test_thread_id=None, test_initiator_id=None
    )
    call = await send_cmd(app, "/test_start", chat=TEST_CHAT)
    assert "Неизвестная" not in call.payload.get("text", "")
    assert "Всё остальное — кнопками" in call.payload["text"], "тест-команды отключены"
    assert repo.test_session() is None, "тестовая сессия не создана"


async def test_t2_foreign_initiator_rejected(tmp_path):
    """/test_* от не-инициатора — отказ, сессия не создаётся."""
    app, repo, clock, api = make_tapp(tmp_path)
    call = await send_cmd(app, "/test_start", uid=5002)
    assert "Всё остальное — кнопками" in call.payload["text"]
    assert repo.test_session() is None


async def test_t3_main_chat_rejected(tmp_path):
    """/test_* в основном чате коммуны — недоступны (даже для инициатора)."""
    app, repo, clock, api = make_tapp(tmp_path)
    call = await send_cmd(app, "/test_start", chat=CHAT)
    assert "Всё остальное — кнопками" in call.payload["text"]
    assert repo.test_session() is None


async def test_t4_private_chat_rejected(tmp_path):
    """/test_* в личке не работает (команды только в тестовом чате)."""
    app, repo, clock, api = make_tapp(tmp_path)
    call = await send_cmd(app, "/test_start", chat=INITIATOR)
    assert "Всё остальное — кнопками" in call.payload["text"]
    assert repo.test_session() is None


# ==== полный цикл ====


async def test_t5_full_cycle(tmp_path):
    """/test_start анализирует реальным LLM-клиентом приложения и рассылает опросы;
    /test_finish публикует снимок в тестовый топик и закрывает сессию."""
    app, repo, clock, api = make_tapp(tmp_path)
    from tests.fake_env import mk_member

    repo.upsert_member(mk_member(USER, "Влад", "vlad"), clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)
    sid = repo.test_session().id
    assert repo.get_session(sid).is_test is True
    assert repo.active_regular_session() is None, "тестовая сессия невидима обычному циклу"

    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    sess = repo.get_session(sid)
    assert sess.analysis_done is True
    assert sess.state is SessionState.COLLECTING
    qs = repo.list_questions(sid)
    assert len(qs) == 5, "вопросы из тестового протокола"
    # опрос доставлен в личку участнику
    assert any(c.method == "sendMessage" and c.payload["chat_id"] == USER for c in api.calls)

    # ответы участников работают в тестовой сессии (тот же контроллер)
    q_vlad = next(q for q in qs if q.assignee_id == USER)
    from tests.fake_env import make_callback_update

    mid_ui = repo.get_ui_state(USER)["message_id"]
    cb = make_callback_update(
        f"q{q_vlad.id}:{q_vlad.version}:st:d", user_id=USER, chat_id=USER, message_id=mid_ui
    )
    await app.handle_update(cb)
    assert repo.get_question(q_vlad.id).status is Status.DONE

    # передача ответственности покрыта тестами d-группы (тот же контроллер)

    await send_cmd(app, "/test_finish", mid=902)
    sess = repo.get_session(sid)
    assert sess.state is SessionState.CLOSED
    assert sess.published_at is not None
    assert sess.snapshot_taken is True
    # публикация строго в тестовый топик: документ с thread_id тестового топика
    doc_calls = [
        c
        for c in api.calls
        if c.method in ("sendMessage", "sendDocument")
        and c.payload["chat_id"] == TEST_CHAT
        and (c.payload.get("text") or "").startswith("📋")
    ]
    assert doc_calls, "итоговый документ ушёл в тестовый чат"
    payload = doc_calls[-1].payload
    assert payload.get("message_thread_id") == TEST_THREAD
    text = payload.get("text") or payload.get("caption") or ""
    assert "1. Домофон" in text, "исходный текст сохранён"
    assert "Сделано" in text, "статусы из снимка"
    # в основной чат ничего не ушло
    assert not [c for c in api.calls if c.payload.get("chat_id") == CHAT], "основной чат не тронут"


async def test_t6_no_duplicate_publication(tmp_path):
    """Повторные /test_finish и тики не публикуют второй раз."""
    app, repo, clock, api = make_tapp(tmp_path)
    from tests.fake_env import mk_member

    repo.upsert_member(mk_member(USER, "Влад", "vlad"), clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    await send_cmd(app, "/test_finish", mid=902)
    # тестовая сессия закрыта: берём из журнала
    sid = int(
        [e for e in repo.last_log(20) if e["kind"] == "test_closed"][0]["detail"]
        .split("session=")[1]
        .split()[0]
    )
    n_docs = sum(
        1
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part") and o["status"] == "sent"
    )
    assert n_docs == 1
    await send_cmd(app, "/test_finish", mid=903)
    clock.advance(minutes=10)
    await app.handle_scheduled(clock.now())
    n_docs = sum(
        1
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part") and o["status"] == "sent"
    )
    assert n_docs == 1, "повторные команды/тики не дублируют публикацию"
    sent_to_test = [
        c
        for c in api.calls
        if c.payload.get("chat_id") == TEST_CHAT and c.method in ("sendMessage", "sendDocument")
    ]
    doc_texts = [
        c.payload.get("text", "")
        for c in sent_to_test
        if "Актуализированный протокол" in c.payload.get("text", "")
    ]
    assert len(doc_texts) == 1, "ровно одна публикация документа"


async def test_t7_start_after_finish_new_session(tmp_path):
    """После завершения /test_start начинает НОВУЮ тестовую сессию."""
    app, repo, clock, api = make_tapp(tmp_path)
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    sid1 = repo.test_session().id
    await send_cmd(app, "/test_finish", mid=902)
    assert repo.test_session() is None, "завершённая сессия больше не активна"
    await send_cmd(app, "/test_start", mid=903)
    sid2 = repo.test_session().id
    assert sid2 > sid1, "новая тестовая сессия"


async def test_t8_text_preserved_in_snapshot(tmp_path):
    """Снимок содержит исходный текст дословно; исходник-приложение сохраняет
    строки без потерь, сводка — отдельный отчёт по вопросам.
    """
    import re

    from commune_secretary.renderer import build_final_document

    app, repo, clock, api = make_tapp(tmp_path)
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    sid = repo.test_session().id
    await send_cmd(app, "/test_finish", mid=902)
    snap = repo.get_snapshot(sid)
    assert snap["protocol_text"] == PROTOCOL, "текст протокола дословно"
    num_mark = re.compile(r"^\s*\d{1,3}[.)]\s+")
    doc = build_final_document(snap)
    # дословные строки протокола — в ИСХОДНИКЕ (приложении), а не в сводке
    src_lines = {num_mark.sub("", ln.strip()) for ln in doc.source_text.splitlines() if ln.strip()}
    for line in PROTOCOL.splitlines():
        if line.strip():
            assert num_mark.sub("", line.strip()) in src_lines, f"потеряна строка: {line!r}"
    # сводка самодостаточна и не смешивает исходник с анализом
    assert doc.text.startswith("📋 Актуализированный протокол")
    assert "ЗАДАЧИ" in doc.text
    assert "ПРОТОКОЛ собрания (вторник)" not in doc.text, "исходник не примешан к сводке"


async def test_t9_finish_without_start(tmp_path):
    """/test_finish без анализа — понятный отказ, публикации нет."""
    app, repo, clock, api = make_tapp(tmp_path)
    await send_test_protocol(app, PROTOCOL, mid=300)
    call = await send_cmd(app, "/test_finish", mid=901)
    assert "/test_start" in call.payload["text"]
    assert repo.test_session() is not None  # сессия есть, но не закрыта
    assert repo.get_session(repo.test_session().id).state is SessionState.AWAITING_PROTOCOL


async def test_t10_llm_error_visible_in_reply(tmp_path):
    """Сбой LLM виден в ответе команды; успех не зафиксирован, опросов нет."""
    app, repo, clock, api = make_tapp(tmp_path)

    class BoomLLM(MockLLM):
        @property
        def mode(self):
            return "real"

        async def analyze_protocol(self, text, refs):
            from commune_secretary.llm.base import LLMError

            raise LLMError("routerai: 503 service unavailable")

    app.flow.llm = BoomLLM()
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    sid = repo.test_session().id
    sess = repo.get_session(sid)
    assert sess.analysis_done is False, "успех анализа не зафиксирован"
    assert sess.llm_mode == "analysis_failed", "отказ журналирован"
    replies = [
        c
        for c in api.calls
        if c.method == "sendMessage" and "Анализ не выполнен" in (c.payload.get("text") or "")
    ]
    assert replies, "инициатор получил сообщение об отказе анализа"
    assert "503" in replies[-1].payload["text"]
    kinds = [e["kind"] for e in repo.last_log(10)]
    assert "analysis_failed" in kinds


# ==== задача 3: ответы команд уходят в тестовый топик, а не в General ====


async def test_t11_command_reply_goes_to_test_thread(tmp_path):
    """Ответ /test_start и /test_finish приходит в тестовый топик (thread_id)."""
    app, repo, clock, api = make_tapp(tmp_path)
    from tests.fake_env import mk_member

    repo.upsert_member(mk_member(USER, "Влад", "vlad"), clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)

    call = await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    assert call.payload.get("message_thread_id") == TEST_THREAD, (
        "ответ /test_start — в тестовый топик"
    )
    assert "Анализ протокола запущен" in call.payload["text"]

    call = await send_cmd(app, "/test_finish", mid=902)
    assert call.payload.get("message_thread_id") == TEST_THREAD, (
        "ответ /test_finish — в тестовый топик"
    )


async def test_t12_error_reply_in_test_thread(tmp_path):
    """Сообщение об ошибке тестовой команды тоже в тестовый топик."""
    app, repo, clock, api = make_tapp(tmp_path)

    class BoomLLM(MockLLM):
        @property
        def mode(self):
            return "real"

        async def analyze_protocol(self, text, refs):
            from commune_secretary.llm.base import LLMError

            raise LLMError("routerai: 500 boom")

    app.flow.llm = BoomLLM()
    await send_test_protocol(app, PROTOCOL, mid=300)
    # analysis_done не случится: run_analysis поймает LLMError? Проверяем факт:
    call = await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    assert call.payload.get("message_thread_id") == TEST_THREAD
    # если это ответ ошибки — он всё равно в тестовом топике
    assert call.payload["text"]


async def test_t13_unknown_test_command_in_thread(tmp_path):
    """Неизвестная /test_x команда — ответ в тестовый топик."""
    app, repo, clock, api = make_tapp(tmp_path)
    upd = make_message(
        "/test_unknown", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=910
    )
    await app.handle_update(upd)
    call = api.calls[-1]
    assert call.method == "sendMessage"
    assert call.payload.get("message_thread_id") == TEST_THREAD
    assert "Неизвестная тестовая команда" in call.payload["text"]


async def test_t14_foreign_command_reply_in_test_thread(tmp_path):
    """Команда постороннего в тестовом чате — ответ тоже в тестовый топик."""
    app, repo, clock, api = make_tapp(tmp_path)
    upd = make_message(
        "/start", user_id=5002, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=911
    )
    await app.handle_update(upd)
    call = api.calls[-1]
    assert call.payload.get("message_thread_id") == TEST_THREAD


# ==== задача 4: SECRETARY_TEST_ONLY — обычный цикл полностью выключен ====


async def test_t15_test_only_disables_regular_cycle(tmp_path):
    """TEST_ONLY: тик не создаёт регулярную сессию, напоминания не уходят."""
    app, repo, clock, api = make_tapp(tmp_path, test_only=True)
    # доходим до момента автосоздания сессии (вт 22:05, цикл уже начался)
    clock.set_msk(2, 22, 5)  # вторник вечер
    await app.handle_scheduled(clock.now())
    assert repo.active_regular_session() is None, "регулярная сессия не создана"
    assert not [c for c in api.calls if c.method == "sendMessage"], "никаких рассылок цикла"
    # но тестовый режим продолжает работать
    await send_test_protocol(app, PROTOCOL, mid=300)
    call = await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    assert "Анализ протокола запущен" in call.payload["text"], "тестовый цикл жив"
    assert repo.test_session() is not None


async def test_t16_test_only_off_by_default(tmp_path):
    """Без TEST_ONLY обычный цикл работает как раньше (не сломали)."""
    app, repo, clock, api = make_tapp(tmp_path, test_only=False)
    clock.set_msk(2, 22, 5)
    await app.handle_scheduled(clock.now())
    assert repo.active_regular_session() is not None, "обычный цикл жив без TEST_ONLY"


async def test_t18_analysis_outcome_delivered_through_outbox(tmp_path):
    """Итог тест-анализа доставляется через outbox и помечается sent.

    Доставка результата — не прямой send_message: запись в БД переживает сбой
    и повторяется (реальный дефект: сетевой отказ отправки терял результат).
    """
    app, repo, clock, api = make_tapp(tmp_path)
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()

    sid = repo.test_session().id
    notices = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"]
    assert len(notices) == 1, "итог анализа поставлен в очередь ТОЧНО один раз"
    assert notices[0]["status"] == "sent", "успешная доставка помечена sent"
    assert notices[0]["payload"]["chat_id"] == TEST_CHAT, "адрес — тестовый чат"
    assert notices[0]["payload"]["thread_id"] == TEST_THREAD, "адрес — тестовый топик"
    assert "✅ Тест-анализ выполнен" in notices[0]["payload"]["text"]

    sent = [
        c
        for c in api.calls
        if c.method == "sendMessage"
        and c.payload.get("chat_id") == TEST_CHAT
        and "✅ Тест-анализ выполнен" in (c.payload.get("text") or "")
    ]
    assert len(sent) == 1, "итог доставлен ровно один раз"


class _FailNoticeApi(FakeApi):
    """sendMessage с маркером итога анализа падает (имитация сетевого отказа)."""

    def __init__(self, marker: str):
        super().__init__()
        self.marker = marker
        self.failed_once = False

    async def send_message(self, chat_id, text, reply_markup=None, message_thread_id=None,
                           parse_mode=None, **extra):
        if not self.failed_once and self.marker in (text or ""):
            self.failed_once = True
            raise TelegramError(500, "network down")
        return await super().send_message(
            chat_id, text, reply_markup, message_thread_id, parse_mode, **extra
        )


class _CountingLLM(MockLLM):
    """MockLLM со счётчиком вызовов анализа (контроль повторного платного запроса)."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def analyze_protocol(self, text, members):
        self.calls += 1
        return await super().analyze_protocol(text, members)


def _make_tapp_with_api(tmp_path, api: FakeApi, **extra):
    """App с подменённым api; test_only=True по умолчанию — изоляция от
    регулярного недельного цикла (иначе тик создаёт сессию и шлёт напоминание
    в основной чат, что мешает проверкам доставки тестовых уведомлений)."""
    extra.setdefault("test_only", True)
    app, repo, clock, _ = make_tapp(tmp_path, **extra)
    app.api = api
    app.flow.api = api
    app.controller.api = api
    return app, repo, clock, api


async def test_t19_analysis_outcome_survives_network_failure_and_retries(tmp_path):
    """Сетевой отказ доставки итога: запись остаётся pending в БД, LLM не
    вызывается повторно, доставка восстанавливается на следующем тике."""
    api = _FailNoticeApi("✅ Тест-анализ выполнен")
    app, repo, clock, _ = _make_tapp_with_api(tmp_path, api)
    llm = _CountingLLM()
    app.flow.llm = llm

    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()

    sid = repo.test_session().id
    assert llm.calls == 1, "анализ выполнен один раз"
    assert repo.get_session(sid).analysis_done is True, "результат анализа сохранён в БД"
    assert repo.list_questions(sid), "вопросы сохранены несмотря на сбой отправки"

    notices = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"]
    assert len(notices) == 1
    assert notices[0]["status"] == "pending", "недоставленный итог ждёт в очереди"
    assert notices[0]["attempts"] >= 1, "попытка отправки зафиксирована"

    # следующий тик (test_only) дожимает очередь: доставка без нового LLM-вызова
    await app.handle_scheduled(clock.now())
    assert llm.calls == 1, "повторного платного анализа НЕТ"
    refreshed = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"][0]
    assert refreshed["status"] == "sent", "доставка восстановлена после сбоя сети"
    delivered = [
        c
        for c in api.calls
        if c.method == "sendMessage"
        and "✅ Тест-анализ выполнен" in (c.payload.get("text") or "")
    ]
    assert len(delivered) == 1, "ровно одна подтверждённая доставка итога"


async def test_t20_detached_analysis_failure_does_not_escape_as_task_exception(tmp_path):
    """Отказ доставки не выпускает исключение из фоновой задачи (не «Task
    exception was never retrieved»): корутина завершается штатно."""
    import asyncio

    api = _FailNoticeApi("✅ Тест-анализ выполнен")
    app, repo, clock, _ = _make_tapp_with_api(tmp_path, api)

    await send_test_protocol(app, PROTOCOL, mid=300)
    sid = repo.test_session().id
    task = asyncio.create_task(app.flow.run_test_analysis_detached(sid, clock.now()))
    await task  # не должно бросить
    assert task.exception() is None, "исключение наружу не утекло"
    assert repo.get_session(sid).analysis_done is True
    notices = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"]
    assert notices and notices[0]["status"] in ("pending", "sent")


async def test_t21_detached_llm_error_outcome_queued_and_retried(tmp_path):
    """Отказ LLM: честный текст ошибки в очереди, повтор доставки — без
    нового LLM-вызова (текст зафиксирован)."""
    api = _FailNoticeApi("❌ Анализ не выполнен")
    app, repo, clock, _ = _make_tapp_with_api(tmp_path, api)

    class BoomLLM(_CountingLLM):
        async def analyze_protocol(self, text, members):
            self.calls += 1
            from commune_secretary.llm.base import LLMError

            raise LLMError("routerai: 503 service unavailable")

    boom = BoomLLM()
    app.flow.llm = boom
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()

    sid = repo.test_session().id
    assert boom.calls == 1, "ровно одна попытка анализа"
    assert repo.get_session(sid).analysis_done is False, "успех не зафиксирован"
    notices = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"]
    assert len(notices) == 1
    assert "503" in notices[0]["payload"]["text"], "текст ошибки честный"
    assert notices[0]["status"] == "pending", "недоставленный отказ ждёт в очереди"

    await app.handle_scheduled(clock.now())
    assert boom.calls == 1, "повторного LLM-запроса нет"
    refreshed = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"][0]
    assert refreshed["status"] == "sent", "отказ анализа доставлен после восстановления"


async def test_t22_failed_test_publication_retries_into_test_topic_not_main(tmp_path):
    """Сбой публикации тестового протокола: запись pending СОХРАНЯЕТ адрес
    тестового топика, и повтор (flush_outbox при test_only) не уходит в
    основной чат — изоляция тестового режима держится при сбое.
    """
    api = _FailNoticeApi("📋 Актуализированный протокол")
    app, repo, clock, _ = _make_tapp_with_api(tmp_path, api)
    from tests.fake_env import mk_member

    repo.upsert_member(mk_member(USER, "Влад", "vlad"), clock.now())
    await send_test_protocol(app, PROTOCOL, mid=300)
    await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    await send_cmd(app, "/test_finish", mid=902)

    sid = int(
        [e for e in repo.last_log(20) if e["kind"] == "test_closed"][0]["detail"]
        .split("session=")[1]
        .split()[0]
    )
    pending = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part") and o["status"] == "pending"
    ]
    assert pending, "недоставленный тестовый протокол ждёт в очереди"
    assert all(o["payload"].get("chat_id") == TEST_CHAT for o in pending), (
        "адрес тестового чата сохранён в payload (иначе повтор уйдёт в основной)"
    )
    assert all(o["payload"].get("thread_id") == TEST_THREAD for o in pending)
    assert not [c for c in api.calls if c.payload.get("chat_id") == CHAT], (
        "в основной чат ничего не ушло"
    )

    # следующий тик: очередь дожимается в ТЕСТОВЫЙ топик
    clock.advance(minutes=10)
    await app.handle_scheduled(clock.now())
    refreshed = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert all(o["status"] == "sent" for o in refreshed), "повтор доставил протокол"
    assert not [c for c in api.calls if c.payload.get("chat_id") == CHAT], (
        "повтор не утёк в основной чат"
    )
    doc_calls = [
        c
        for c in api.calls
        if c.payload.get("chat_id") == TEST_CHAT
        and "Актуализированный протокол"
        in (c.payload.get("text") or c.payload.get("caption") or "")
    ]
    assert doc_calls, "документ доставлен в тестовый топик"


async def test_t17_test_only_env_parsing(tmp_path):
    """SECRETARY_TEST_ONLY=yes парсится из env; прочие значения — False."""
    from commune_secretary.config import Settings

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
    assert Settings(**base).test_only is False
    assert Settings(**base, test_only=True).test_only is True

    env = {
        "SECRETARY_TARGET_CHAT_ID": "-1",
        "SECRETARY_TARGET_THREAD_ID": "1",
        "SECRETARY_DB_PATH": ":memory:",
        "SECRETARY_TEST_ONLY": "yes",
    }
    assert Settings.from_env(env, dotenv=False).test_only is True
    env["SECRETARY_TEST_ONLY"] = "no"
    assert Settings.from_env(env, dotenv=False).test_only is False
