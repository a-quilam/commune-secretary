"""Регрессии надёжности анализа (GorSec): восстановление после отказа LLM и
отсутствие молчаливой потери вопросов.

  G2-01 отказ LLM: успех не зафиксирован, вопросов и опросов нет, отказ журналирован;
  G2-02 автоматических повторов НЕТ: один вызов LLM на сессию, тики не повторяют;
  G2-03 после отказа — явная диагностика в целевой топик (outbox/notice), один раз;
  G2-04 крах после отправки запроса: повторный автоматический вызов НЕ делается
        (отметка попытки в SQLite стоит ДО сетевого вызова);
  G2-05 дедлайн при отказе анализа: диагностика, НЕ финальный протокол; исходник цел,
        личных опросов нет; состояние closed_no_protocol;
  G2-06 структурная неполнота ответа (недословная цитата) -> unverified, вопросов нет;
  G2-07 полный повтор пункта отбрасывается, но ответ НЕ отклоняется целиком;
  G2-08 пустой items-список — валидная схема, но событие analysis_empty_items в журнале;
  G2-09 реальные ответы не «падают» при структурно корректном ответе (контроль);
  G2-10 тестовый режим и недельный цикл ведут себя согласованно при отказе анализа.
"""

from __future__ import annotations

import pytest

from commune_secretary.domain import SessionState
from commune_secretary.llm.base import LLMError
from commune_secretary.llm.mock import MockLLM
from tests.fake_env import make_message
from tests.test_a2_analysis import CHAT, SAMPLE, THREAD, TUE_ANALYSIS, make_app
from tests.test_a_schedule import register_members
from tests.test_f_scenarios import PROTOCOL, send_protocol


class FlakyOnceLLM(MockLLM):
    """Первые N вызовов падают, дальше — обычный детерминированный mock."""

    def __init__(self, failures: int = 1):
        super().__init__()
        self.failures = failures
        self.calls = 0

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, refs):
        self.calls += 1
        if self.calls <= self.failures:
            raise LLMError("routerai: 503 service unavailable")
        return await super().analyze_protocol(text, refs)


class AlwaysFailLLM(MockLLM):
    """Отказ на каждом вызове (постоянный сбой модели)."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, refs):
        self.calls += 1
        raise LLMError("routerai: 503 service unavailable")


async def _seed_with_protocol(tmp_path, llm):
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())  # первый анализ (падает)
    return app, repo, clock, api


def _notices(repo, sid) -> list[dict]:
    return [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"]


# ==== G2-01: отказ — ничего не зафиксировано ====


async def test_g2_01_failure_fixates_nothing(tmp_path):
    llm = AlwaysFailLLM()
    app, repo, clock, api = await _seed_with_protocol(tmp_path, llm)
    sid = repo.active_session().id
    sess = repo.get_session(sid)
    assert sess.analysis_done is False
    assert sess.state is SessionState.AWAITING_PROTOCOL
    assert sess.llm_mode == "analysis_failed"
    assert repo.list_questions(sid) == []
    assert repo.poll_delivery(sid, 5001) is None
    kinds = [e["kind"] for e in repo.last_log(30)]
    assert "analysis_failed" in kinds and "analysis_done" not in kinds
    # исходный текст корпуса сохранён без изменений
    corpus = app.flow._weekly_corpus(repo.get_session(sid))
    assert SAMPLE in corpus.source_text
    assert corpus.messages and corpus.messages[0].text == SAMPLE


# ==== G2-02: автоматических повторов НЕТ ====


async def test_g2_02_no_automatic_retries(tmp_path):
    """Ровно один вызов LLM на сессию: ни частые тики, ни любые задержки не повторяют."""
    llm = AlwaysFailLLM()
    app, repo, clock, api = await _seed_with_protocol(tmp_path, llm)
    sid = repo.active_session().id
    assert llm.calls == 1, "первый анализ — сразу по расписанию (вт 12:00)"

    # тики каждые 10 минут: автоматических повторов нет
    for _ in range(5):
        clock.advance(minutes=10)
        await app.handle_scheduled(clock.now())
    assert llm.calls == 1, "частые тики не повторяют анализ"

    # и через любое время (час, три, до дедлайна) — вызовов ровно один
    for _ in range(4):
        clock.advance(hours=1)
        await app.handle_scheduled(clock.now())
    assert llm.calls == 1, "автоматических повторов нет вообще (не только по таймеру)"
    assert repo.list_questions(sid) == [], "вопросы не создавались"


# ==== G2-03: постоянный сбой — явная диагностика, один раз ====


async def test_g2_03_persistent_failure_diagnosed(tmp_path):
    llm = AlwaysFailLLM()
    app, repo, clock, api = await _seed_with_protocol(tmp_path, llm)
    sid = repo.active_session().id
    assert llm.calls == 1

    # ни одного повтора; тик после отказа выставляет диагностику
    clock.advance(minutes=1)
    await app.handle_scheduled(clock.now())

    notices = _notices(repo, sid)
    assert len(notices) == 1, "диагностика поставлена в outbox один раз"
    assert notices[0]["status"] == "sent", "уведомление доставлено в целевой топик"
    assert "анализ не завершён" in notices[0]["payload"]["text"]
    sent = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "анализ не завершён" in (c.payload.get("text") or "")
    ]
    assert len(sent) == 1 and sent[0].payload["message_thread_id"] == THREAD
    assert "analysis_failed_notified" in [e["kind"] for e in repo.last_log(30)]

    # повторные тики не плодят второе уведомление и не вызывают модель
    for _ in range(3):
        clock.advance(hours=1)
        await app.handle_scheduled(clock.now())
    assert len(_notices(repo, sid)) == 1
    assert llm.calls == 1, "модель больше не вызывается автоматически"


# ==== G2-04: крах после отправки запроса — повторного вызова нет ====


class CrashAfterSendLLM(MockLLM):
    """Отправляет запрос (счётчик растёт), затем «процесс умирает» (BaseException)."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, refs):
        self.calls += 1
        # имитация SIGKILL/аварии ПОСЛЕ сетевого вызова, но до сохранения отказа:
        # BaseException не перехватывается обычным except LLMError
        raise BaseException("процесс убит после отправки запроса")


async def test_g2_04_crash_after_request_does_not_recall(tmp_path):
    """Аварийное завершение после отправки запроса: модель повторно НЕ вызывается.

    Реальный риск SIGKILL между сетевым вызовом и сохранением результата.
    Отметка о потраченной попытке пишется в SQLite ДО вызова, поэтому даже
    «рестарт» (новое приложение на той же базе) не запускает второй анализ.
    """
    llm = CrashAfterSendLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    with pytest.raises(BaseException):  # noqa: B017 — имитация SIGKILL, не Exception
        await app.handle_scheduled(clock.now())  # первый анализ: крах после отправки
    assert llm.calls == 1

    # «рестарт» на той же БД: попытка уже потрачена — второго вызова нет
    app2, repo2, clock2, api2 = make_app(tmp_path, llm=llm)
    clock2.set(TUE_ANALYSIS)
    await app2.handle_scheduled(clock2.now())
    assert llm.calls == 1, "после краха и рестарта модель не вызывается снова"
    sid = repo2.active_regular_session().id
    assert repo2.list_questions(sid) == []
    assert repo2.get_session(sid).analysis_done is False
    assert repo2.meta_get(f"analysis_attempt:{sid}") is not None, "попытка зафиксирована до вызова"


# ==== G2-05: дедлайн при отказе анализа ====


async def test_g2_05_deadline_after_failure_no_final_protocol(tmp_path):
    """Отказ анализа не подаётся как финальный протокол: диагностика, исходник цел."""
    from commune_secretary.clock import compute_cycle, msk

    llm = AlwaysFailLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    await send_protocol(app, PROTOCOL, mid=101)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())  # анализ упал
    sid = repo.find_session_by_cycle(compute_cycle(clock.now()).start).id
    assert repo.get_session(sid).analysis_done is False

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())  # дедлайн
    sess = repo.get_session(sid)
    assert sess.state is SessionState.CLOSED_NO_PROTOCOL, "нет ложного финального протокола"
    assert repo.list_questions(sid) == [], "вопросов нет — опросов не было"
    finals = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert finals == [], "непроанализированный протокол НЕ публикуется как итог"
    notices = _notices(repo, sid)
    assert notices and "анализ не завершён" in notices[0]["payload"]["text"]
    snap = repo.get_snapshot(sid)
    assert snap is not None and PROTOCOL.strip() in snap["protocol_text"], "исходник сохранён"
    # личных опросов не было никому
    for uid in (5001, 5002, 5003, 5004):
        d = repo.poll_delivery(sid, uid)
        assert d is None or d["status"] != "sent"


# ==== G2-06/G2-07: структурная неполнота -> отказ целиком ====


class NonverbatimLLM(MockLLM):
    """Ответ с недословной цитатой (структурный дефект ответа)."""

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, refs):
        from commune_secretary.llm.base import AnalysisItem, ClassificationResult

        return ClassificationResult(
            items=[
                AnalysisItem(quote="Нужно купить хлеб быстрее", category="task"),
                AnalysisItem(quote="Гоша займётся", category="task"),
            ],
            model="bad",
        )


class DuplicateLLM(MockLLM):
    """Ответ с дублирующейся цитатой (два item — один вопрос)."""

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, refs):
        from commune_secretary.llm.base import ClassificationResult

        real = await super().analyze_protocol(text, refs)
        first = real.items[0]
        dup = first.model_copy()
        return ClassificationResult(items=[first, dup], model="dup")


async def _seed_first_crash(tmp_path, llm):
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    return app, repo, clock, api


async def test_g2_06_nonverbatim_fails_atomically(tmp_path):
    app, repo, clock, api = await _seed_first_crash(tmp_path, NonverbatimLLM())
    sid = repo.active_session().id
    assert repo.list_questions(sid) == [], "ни одного вопроса из невалидного ответа"
    assert repo.get_session(sid).llm_mode == "analysis_failed"
    assert repo.poll_delivery(sid, 5001) is None, "опросов нет"


async def test_g2_07_duplicate_quotes_do_not_break_run(tmp_path):
    """Точный повтор пункта отбрасывается, но ответ НЕ отклоняется целиком:
    достоверные вопросы создаются (ТЗ A6)."""
    app, repo, clock, api = await _seed_first_crash(tmp_path, DuplicateLLM())
    sid = repo.active_session().id
    qs = repo.list_questions(sid)
    assert qs, "достоверные вопросы созданы"
    keys = {(q.source_message_id, q.quote_start, q.quote_end) for q in qs}
    assert len(qs) == len(keys), "дубль не превращается в вопрос-дубль"
    assert repo.get_session(sid).llm_mode != "analysis_failed"


# ==== G2-08: пустой items — валидная схема, но журналируется ====


class EmptyLLM(MockLLM):
    async def analyze_protocol(self, text, refs):
        from commune_secretary.llm.base import ClassificationResult

        return ClassificationResult(items=[], model="empty")


async def test_g2_08_empty_items_valid_schema_logged(tmp_path):
    app, repo, clock, api = await _seed_first_crash(tmp_path, EmptyLLM())
    sid = repo.active_session().id
    sess = repo.get_session(sid)
    assert sess.analysis_done is True, "пустой items — не отказ схемы, анализ завершён"
    assert repo.list_questions(sid) == []
    kinds = [e["kind"] for e in repo.last_log(20)]
    assert "analysis_empty_items" in kinds, "пустой результат зафиксирован в журнале"


# ==== G2-09: структурно корректный ответ проходит (контроль) ====


async def test_g2_09_valid_response_passes(tmp_path):
    llm = FlakyOnceLLM(failures=0)
    app, repo, clock, api = await _seed_first_crash(tmp_path, llm)
    sid = repo.active_session().id
    assert repo.get_session(sid).analysis_done is True
    assert repo.list_questions(sid), "вопросы созданы"
    assert "analysis_failed" not in [e["kind"] for e in repo.last_log(20)]


# ==== G2-11..13: исправления по независимому ревью ====


async def test_g2_11_partial_analysis_replaced_atomically(tmp_path):
    """P1: частичный набор без analysis_done при повторе заменяется целиком.

    Сбой между вставкой вопросов и сменой состояния не оставляет смеси двух
    разборов и устаревших local_no: повтор фиксирует результат одной транзакцией.
    """
    from commune_secretary.clock import compute_cycle, msk
    from commune_secretary.domain import Category

    llm = FlakyOnceLLM(failures=0)
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    await send_protocol(app, PROTOCOL, mid=101)
    sid = repo.find_session_by_cycle(compute_cycle(clock.now()).start).id

    # имитация краша: 2 «мусорных» вопроса вставлены, state не сменён
    repo.insert_question(sid, 1, "block:99", "СТАРЫЙ РАЗБОР", Category.TASK, None, None)
    repo.insert_question(sid, 2, "block:98", "ЕЩЁ МУСОР", Category.TASK, None, None)

    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sess = repo.get_session(sid)
    assert sess.analysis_done is True and sess.state is SessionState.COLLECTING
    texts = [q.source_text for q in repo.list_questions(sid)]
    assert "СТАРЫЙ РАЗБОР" not in texts and "ЕЩЁ МУСОР" not in texts, "мусор заменён"
    assert texts and all(t in PROTOCOL for t in texts), "только вопросы нового разбора"


async def test_g2_12_nonverbatim_not_anchored_from_glued_quote(tmp_path):
    """P2: цитата, которую locate_quote умеет «сшить», НЕ принимается как вопрос."""

    class GluedLLM(MockLLM):
        @property
        def mode(self):
            return "real"

        async def analyze_protocol(self, text, refs):
            from commune_secretary.llm.base import AnalysisItem, ClassificationResult

            # строка есть в тексте, но с добавленным текстом — не дословно
            return ClassificationResult(
                items=[
                    AnalysisItem(
                        quote="Присутствовали: Ян, Влад, Яся, Марк, Лиза ДОБАВКА",
                        category="discussion",
                    )
                ],
                model="glued",
            )

    app, repo, clock, api = make_app(tmp_path, llm=GluedLLM())
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    assert repo.list_questions(sid) == [], "сшитая/дописанная цитата не становится вопросом"
    assert repo.get_session(sid).llm_mode == "analysis_failed"


def test_g2_13_failure_flag_and_timestamp_single_transaction(tmp_path):
    """P2: llm_mode и время попытки пишутся согласованно (нет «флага без времени»)."""
    from commune_secretary.clock import msk
    from commune_secretary.storage import Repo, connect

    repo = Repo(connect(str(tmp_path / "g213.db")))
    from commune_secretary.domain import SessionState as SS

    clock_time = msk(2026, 1, 13, 12, 0, 5)
    s = repo.create_session(clock_time, clock_time, SS.AWAITING_PROTOCOL, clock_time)
    from commune_secretary.llm.mock import MockLLM
    from commune_secretary.scheduler import SessionFlow

    flow = SessionFlow(repo=repo, api=type("A", (), {})(), clock=type("C", (), {})(),
                       settings=None, llm=MockLLM())
    from commune_secretary.llm.base import LLMError

    flow._mark_analysis_failed(repo.get_session(s.id), LLMError("boom"), clock_time)
    assert repo.get_session(s.id).llm_mode == "analysis_failed"
    assert repo.meta_get(f"analysis_failed_at:{s.id}")
    assert "analysis_failed" in [e["kind"] for e in repo.last_log(5)]


# ==== G2-10: тестовый режим согласован с недельным ====


async def test_g2_10_test_mode_consistent(tmp_path):
    """Отказ в тестовом режиме: успех не зафиксирован, отказ виден инициатору."""
    from tests.test_t_testmode import (
        TEST_THREAD,
        make_tapp,
        send_cmd,
        send_test_protocol,
    )

    app, repo, clock, api = make_tapp(tmp_path)
    app.flow.llm = AlwaysFailLLM()
    await send_test_protocol(app, PROTOCOL, mid=300)
    call = await send_cmd(app, "/test_start", mid=901)
    await app.drain()
    assert call.payload.get("message_thread_id") == TEST_THREAD
    sid = repo.test_session().id
    sess = repo.get_session(sid)
    assert sess.analysis_done is False
    assert sess.llm_mode == "analysis_failed"
    replies = [
        c
        for c in api.calls
        if c.method == "sendMessage" and "Анализ не выполнен" in (c.payload.get("text") or "")
    ]
    assert replies, "инициатор получил честное сообщение об отказе"
    assert repo.list_questions(sid) == []
