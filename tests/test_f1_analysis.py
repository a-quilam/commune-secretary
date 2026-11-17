"""Группа F1: анализ протокола (ТЗ F1, части A/A5/A6/A7).

Проверки: точная цитата; переносы строк и пробелы; Unicode-различия;
действительно вымышленная цитата; ошибочный ID сообщения; дубли одного
вопроса; несколько задач в одном пункте; несколько сообщений об одном
вопросе; противоречивые решения; отсутствующий ответственный; частично
корректный ответ; ошибочный JSON; сохранение сырых результатов; перепарсинг
без сети; SIGKILL/рестарт до и после сохранения ответа; отсутствие
автоматических повторов.

Никакой сети: только детерминированные компоненты + фейковый Telegram.
"""

from __future__ import annotations

import pytest

from commune_secretary.analysis import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_PARTIAL,
    VerificationOutcome,
    canonical_corpus_hash,
    parse_raw_response,
    verify_items,
)
from commune_secretary.clock import msk
from commune_secretary.domain import Category, SessionState
from commune_secretary.llm.base import (
    AnalysisItem,
    ClassificationResult,
    LLMError,
    QuoteStatus,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.quotecheck import index_from_text
from tests.fake_env import make_message
from tests.test_a2_analysis import CHAT, SAMPLE, THREAD, TUE_ANALYSIS, make_app, seed_collecting
from tests.test_a_schedule import register_members


class _CountingLLM(MockLLM):
    """MockLLM со счётчиком вызовов: ловит ЛЮБОЙ повторный автоматический вызов."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def analyze_protocol(self, text, members):
        self.calls += 1
        return await super().analyze_protocol(text, members)

HEADING = "Протокол собрания 6 января\nПрисутствовали: Ян, Влад\nСекретарь: Ян\n\n"


def _result(*items: AnalysisItem) -> ClassificationResult:
    return ClassificationResult(items=list(items))


def _item(quote: str, category=Category.TASK, **kw) -> AnalysisItem:
    return AnalysisItem(quote=quote, category=category, **kw)


# ==== F1-01: точная цитата ====


def test_f1_01_exact_quote_verified() -> None:
    text = HEADING + "1. Нужно купить хлеб в магазине до пятницы.\n"
    outcome = verify_items(_result(_item("Нужно купить хлеб в магазине до пятницы.")), index_from_text(text))
    assert outcome.state == RUN_COMPLETE
    v = outcome.verified[0]
    assert v.status is QuoteStatus.VERIFIED
    assert v.matched == "Нужно купить хлеб в магазине до пятницы."
    assert text[v.start : v.end] == v.matched, "диапазон указывает на дословный фрагмент"


# ==== F1-02: переносы строк и пробелы ====


def test_f1_02_linebreaks_and_spaces_normalized() -> None:
    text = "1. Первый пункт\n   продолжение пункта\n"
    # цитата с иным пробельным заполнением (несколько пробелов/перенос)
    outcome = verify_items(_result(_item("Первый пункт   продолжение пункта")), index_from_text(text))
    assert not outcome.unverified
    v = outcome.verified[0]
    assert v.status is QuoteStatus.RECOVERED, "нормализация whitespace -> recovered"
    assert v.matched == "Первый пункт\n   продолжение пункта"


# ==== F1-03: Unicode-различия (типографика) ====


def test_f1_03_unicode_typography_recovered() -> None:
    text = "1. Сделать — отчёт «важный» и\u00a0таблицу.\n"
    quote = 'Сделать - отчёт "важный" и таблицу.'
    outcome = verify_items(_result(_item(quote)), index_from_text(text))
    assert outcome.verified and not outcome.unverified
    v = outcome.verified[0]
    assert v.status is QuoteStatus.RECOVERED
    assert v.matched == "Сделать — отчёт «важный» и\u00a0таблицу.", "возвращён ДОСЛОВНЫЙ фрагмент"


def test_f1_03b_unicode_difference_not_a_match() -> None:
    """Различие НЕ в типографике (ё->е) нормализацией не покрывается."""
    text = "1. Нужно подстричь газон у подъезда.\n"
    outcome = verify_items(_result(_item("Нужно подстрич газон у подъезда.")), index_from_text(text))
    assert not outcome.verified and outcome.unverified


# ==== F1-04: действительно вымышленная цитата ====


def test_f1_04_fabricated_quote_unverified() -> None:
    outcome = verify_items(_result(_item("Такого текста в протоколе нет")), index_from_text(SAMPLE))
    assert not outcome.verified
    assert len(outcome.unverified) == 1
    assert "не найдена дословно" in outcome.unverified[0].reason
    assert outcome.state == RUN_FAILED, "пункты были, но ни один не подтверждён"


async def test_f1_04b_fabricated_quote_does_not_become_question(tmp_path) -> None:
    """Планировщик: выдуманная цитата не создаёт вопрос (A6)."""

    class FabricatorLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            res = await super().analyze_protocol(text, members)
            extra = _item("Такой строки в протоколе нет вообще")
            return res.model_copy(update={"items": [*res.items, extra]})

    _app, repo, _clock, _api, sid = await seed_collecting(tmp_path, llm=FabricatorLLM())
    for q in repo.list_questions(sid):
        assert q.source_text in SAMPLE


# ==== F1-05: ошибочный ID сообщения ====


def test_f1_05_wrong_message_id_unverified() -> None:
    outcome = verify_items(
        _result(_item("Нужно купить хлеб в магазине до пятницы", source_message_id="999")),
        index_from_text(SAMPLE),
    )
    assert not outcome.verified
    assert "не найдено в корпусе" in outcome.unverified[0].reason


def test_f1_05b_correct_message_id_restricts_search() -> None:
    from commune_secretary.quotecheck import CorpusIndex

    idx = CorpusIndex([("1", "Хлеб есть."), ("2", "Хлеба нет.")])
    # цитата встречается только во втором сообщении: с чужим id не находится
    assert idx.locate("Хлеба нет.", "1").status is QuoteStatus.UNVERIFIED
    hit = idx.locate("Хлеба нет.", "2")
    assert hit.status is QuoteStatus.VERIFIED and hit.message_id == "2"


# ==== F1-06: дубли одного вопроса ====


def test_f1_06_duplicate_quotes_collapse_to_one() -> None:
    q = "Нужно купить хлеб в магазине до пятницы"
    outcome = verify_items(_result(_item(q), _item(q)), index_from_text(SAMPLE))
    assert len(outcome.verified) == 1, "один вопрос, а не два"
    assert outcome.duplicates == [(2, 1)]
    assert outcome.total == 2


async def test_f1_06b_exact_repeat_dropped_but_run_succeeds(tmp_path) -> None:
    """Полный повтор пункта отбрасывается как дубль ответа модели, НО не
    отклоняет весь ответ: остальные достоверные пункты становятся вопросами
    (ТЗ A6). Совпадение текста само по себе — не повод удалять вопрос."""

    class DuplicateLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            res = await super().analyze_protocol(text, members)
            if res.items:
                return res.model_copy(update={"items": [*res.items, res.items[0]]})
            return res

    _app, repo, _clock, _api, sid = await seed_collecting(tmp_path, llm=DuplicateLLM())
    qs = repo.list_questions(sid)
    n_unique = len({(q.source_message_id, q.quote_start, q.quote_end) for q in qs})
    assert len(qs) == n_unique, "точный повтор не создал вопрос-дубль"
    assert qs, "достоверные пункты всё же стали вопросами"
    run = repo.latest_analysis_run(sid)
    assert run["state"] == RUN_COMPLETE
    assert "analysis_duplicate_items" in [e["kind"] for e in repo.last_log(20)]


# ==== F1-07: несколько задач в одном пункте ====


async def test_f1_07_multiple_tasks_in_one_item(tmp_path) -> None:
    """Один пункт протокола содержит ДВЕ задачи: два вопроса из одного блока.

    Модель может выделить в одном пункте несколько задач — каждая становится
    отдельным вопросом, но обе цитаты относятся к ОДНОМУ исходному блоку.
    """
    protocol = (
        HEADING
        + "1. Нужно купить хлеб в магазине до пятницы и надо починить кран "
        "в ванной комнате — оба дела на этой неделе.\n"
    )

    class MultiTaskLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            return ClassificationResult(
                items=[
                    _item("Нужно купить хлеб в магазине до пятницы", owner="Ян"),
                    _item("надо починить кран в ванной комнате", owner="Влад"),
                ]
            )

    app, repo, clock, _api = make_app(tmp_path, llm=MultiTaskLLM())
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(
        make_message(protocol, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    )
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    qs = repo.list_questions(sid)
    assert len(qs) == 2, "две задачи одного пункта — два вопроса"
    assert {q.source_text for q in qs} == {
        "Нужно купить хлеб в магазине до пятницы",
        "надо починить кран в ванной комнате",
    }, "цитаты сохранены дословно"
    assert len({q.source_anchor for q in qs}) == 1, "обе цитаты — из одного блока"


# ==== F1-08: несколько сообщений об одном вопросе ====


async def test_f1_08_messages_from_several_messages(tmp_path) -> None:
    app, repo, clock, _api = make_app(tmp_path)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())  # сессия + запрос протокола
    clock.advance(hours=1)
    await app.handle_update(make_message(HEADING + "1. Нужно купить хлеб — Ян.\n", user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=201))
    await app.handle_update(make_message("2. Надо починить кран — Влад.\n", user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=202))
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    qs = repo.list_questions(sid)
    assert len(qs) == 2, "оба сообщения корпуса попали в анализ"
    # source_message_id вопросов указывает на реальные сообщения корпуса
    assert len({q.source_anchor for q in qs}) == 2
    corpus = app.flow._weekly_corpus(repo.get_session(sid))  # noqa: SLF001 — диагностика корпуса
    assert set(corpus.message_ids) == {201, 202}


# ==== F1-09: противоречивые решения ====


def test_f1_09_contradictory_decisions_both_kept() -> None:
    text = "1. Решим: закупаем дрова.\n\n2. Не закупаем дрова на этой неделе.\n"
    items = [
        _item("Решим: закупаем дрова.", Category.DECISION, decision_state="open"),
        _item("Не закупаем дрова на этой неделе.", Category.DECISION, decision_state="rejected"),
    ]
    outcome = verify_items(_result(*items), index_from_text(text))
    assert outcome.state == RUN_COMPLETE
    assert len(outcome.verified) == 2
    states = {v.item.decision_state.value for v in outcome.verified}
    assert states == {"open", "rejected"}, "противоречие не разрешается в анализе — оба пункта сохранены"


# ==== F1-10: отсутствующий ответственный ====


def test_f1_10_missing_owner_is_allowed() -> None:
    outcome = verify_items(
        _result(_item("Нужно купить хлеб в магазине до пятницы", owner=None)),
        index_from_text(SAMPLE),
    )
    assert outcome.verified[0].item.owner is None
    assert outcome.state == RUN_COMPLETE


# ==== F1-11: частично корректный ответ ====


async def test_f1_11_partial_response_registry(tmp_path) -> None:
    class PartialLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            res = await super().analyze_protocol(text, members)
            bad = _item("Такой строки нет вообще")
            return res.model_copy(update={"items": [*res.items, bad]})

    app, repo, clock, api, sid = await seed_collecting(tmp_path, llm=PartialLLM())
    assert repo.latest_analysis_run(sid)["state"] == RUN_PARTIAL
    assert repo.count_unverified_items(sid) == 1
    assert repo.list_questions(sid), "подтверждённые пункты остались вопросами"
    # уведомление суперадмина с количеством и причинами (A6)
    notices = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"]
    assert any("Неподтверждённых пунктов: 1" in (o["payload"].get("text") or "") for o in notices)


# ==== F1-12: ошибочный JSON ====


def test_f1_12_invalid_json_is_llm_error() -> None:
    for raw in ("{не json", "", "[1,2,3]", "{}"):
        with pytest.raises(LLMError):
            parse_raw_response(raw, ClassificationResult)


# ==== F1-13: сохранение сырых результатов до валидации ====


async def test_f1_13_raw_response_saved_before_validation(tmp_path) -> None:
    """Сырой ответ сохраняется в analysis_runs ДО любой валидации (A5)."""
    raw = '{"items": [{"quote": "нет такой строки", "category": "task"}]}'

    class RawLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            return ClassificationResult(
                items=[_item("нет такой строки")], model="spy", raw_response=raw
            )

    _app, repo, _clock, _api, sid = await seed_collecting(tmp_path, llm=RawLLM())
    run = repo.latest_analysis_run(sid)
    assert run["raw_response"] == raw, "сырой ответ сохранён даже при провале подтверждения"
    assert run["state"] == RUN_FAILED


# ==== F1-14: перепарсинг без сети ====


def test_f1_14_replay_without_network(monkeypatch) -> None:
    import json as _json

    quote = "Нужно купить хлеб в магазине до пятницы"
    raw = _json.dumps({"items": [{"quote": quote, "category": "task"}]}, ensure_ascii=False)
    # любая попытка открыть сокет — провал теста
    import socket

    def _boom(*_a, **_kw):
        raise AssertionError("перепарсинг не должен выходить в сеть")

    monkeypatch.setattr(socket.socket, "connect", _boom)
    result = parse_raw_response(raw, ClassificationResult)
    assert [i.quote for i in result.items] == ["Нужно купить хлеб в магазине до пятницы"]
    outcome = verify_items(result, index_from_text(SAMPLE))
    assert outcome.verified, "сохранённый ответ перепроверяется локально"
    # canonical_corpus_hash работает без сети (хеш стабилен и непуст)
    assert len(canonical_corpus_hash(_corpus_from_text(SAMPLE))[:]) == 64


def _corpus_from_text(text: str):
    """Минимальный корпус для проверки canonical_corpus_hash без сети."""
    from commune_secretary.ingest import build_corpus

    return build_corpus([{"message_id": 1, "chat_id": 1, "payload": {"text": text}}])


# ==== F1-15: SIGKILL/рестарт до и после сохранения ответа ====


async def test_f1_15a_kill_before_save_no_retry(tmp_path) -> None:
    """Крах ДО сохранения ответа: попытка уже отмечена — второй раз не вызываем.

    Ключ к не-вакуумности: «рестарт» продолжается В ОКНЕ анализа (вт 12:00+5м),
    иначе планировщик и не пытался бы вызвать модель. Тики внутри окна с новым
    (уже поднятым) приложением не должны вызвать LLM повторно.
    """

    class CrashAfterSendLLM(MockLLM):
        def __init__(self):
            super().__init__()
            self.calls = 0

        @property
        def mode(self):
            return "real"

        async def analyze_protocol(self, text, members):
            self.calls += 1
            raise KeyboardInterrupt("SIGKILL после отправки запроса")

    llm = CrashAfterSendLLM()
    app, repo, clock, _api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200))
    clock.set(TUE_ANALYSIS)
    with pytest.raises(BaseException):  # noqa: B017 — имитация SIGKILL
        await app.handle_scheduled(clock.now())
    assert llm.calls == 1
    sid = repo.active_session().id
    assert repo.meta_get(f"analysis_attempt:{sid}"), "попытка отмечена ДО вызова"
    # «рестарт» на той же базе, ВНУТРИ окна анализа (вт 12:00..12:05)
    counter = _CountingLLM()
    app2, repo2, clock2, _api2 = make_app(tmp_path, llm=counter)
    clock2.set(msk(2026, 1, 13, 12, 1))  # тот же вторник, окно анализа
    for _ in range(4):
        await app2.handle_scheduled(clock2.now())
        clock2.advance(minutes=1)
    assert counter.calls == 0, "после SIGKILL модель повторно НЕ вызывается"
    assert repo2.list_questions(sid) == [], "автоматического повтора после SIGKILL нет"


async def test_f1_15b_restart_after_save_keeps_result(tmp_path) -> None:
    """Рестарт ПОСЛЕ сохранения: результат цел, второго вызова нет."""
    app, repo, clock, _api, sid = await seed_collecting(tmp_path, llm=None)
    n_before = len(repo.list_questions(sid))
    assert n_before > 0 and repo.get_session(sid).analysis_done is True
    counter = _CountingLLM()
    app2, repo2, clock2, _api2 = make_app(tmp_path, llm=counter)
    clock2.set(TUE_ANALYSIS)  # окно анализа: планировщик попытался бы вызвать LLM
    for _ in range(3):
        await app2.handle_scheduled(clock2.now())
        clock2.advance(minutes=1)
    assert counter.calls == 0, "анализ уже выполнен — повторного вызова нет"
    assert len(repo2.list_questions(sid)) == n_before


# ==== F1-16: отсутствие автоматических повторов ====


async def test_f1_16_no_automatic_retries_on_failure(tmp_path) -> None:
    class AlwaysFailLLM(MockLLM):
        def __init__(self):
            super().__init__()
            self.calls = 0

        @property
        def mode(self):
            return "real"

        async def analyze_protocol(self, text, members):
            self.calls += 1
            raise LLMError("routerai: 503 service unavailable")

    llm = AlwaysFailLLM()
    app, repo, clock, _api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200))
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    assert llm.calls == 1
    # Тики ВНУТРИ окна анализа и вне его — повторов нет (окно 12:00..12:05)
    for _ in range(10):
        clock.advance(minutes=1)
        await app.handle_scheduled(clock.now())
    clock.advance(hours=3)  # позднее в тот же день — модель не догоняем
    for _ in range(3):
        clock.advance(minutes=30)
        await app.handle_scheduled(clock.now())
    assert llm.calls == 1, "ни тики в окне, ни задержки не повторяют анализ"
    sid = repo.active_session().id
    assert repo.get_session(sid).state is SessionState.AWAITING_PROTOCOL
    assert repo.list_questions(sid) == []


# ==== вспомогательное: проверка инвариантов VerificationOutcome ====


def test_f1_17_outcome_total_and_state() -> None:
    empty = VerificationOutcome()
    assert empty.state == RUN_COMPLETE and empty.total == 0
    one_good = verify_items(
        _result(_item("Нужно купить хлеб в магазине до пятницы")), index_from_text(SAMPLE)
    )
    assert one_good.state == RUN_COMPLETE and one_good.total == 1
    mixed = verify_items(
        _result(
            _item("Нужно купить хлеб в магазине до пятницы"),
            _item("Такого текста нет в протоколе"),
        ),
        index_from_text(SAMPLE),
    )
    assert mixed.state == RUN_PARTIAL and mixed.total == 2
    assert len(mixed.unverified) == 1
    u = mixed.unverified[0]
    assert u.index == 2 and "не найдена дословно" in u.reason
    assert mixed.unverified_summary().startswith("#2: цитата не найдена дословно")
    assert "Такого текста нет" in mixed.unverified_summary()
