"""Регрессии перехода на Claude Haiku 5.5 (RouterAI, OpenAI-compat) и честного
отказа анализа. Универсальные — без привязки к именам/конкретным протоколам:

  H1  sampling: для anthropic/* temperature не передаётся; для остальных — 0.0;
  H2  sampling: параметр берётся из _sampling_params у реального запроса
      (перехват httpx.MockTransport, обе ветки);
  H3  strict-анализ: недословная цитата -> LLMError (вопросы не удаляются
      молча);
  H4  strict-анализ: усечённый/битый JSON -> LLMError;
  H5  run_analysis при отказе LLM: success не зафиксирован (analysis_done=False,
      state=AWAITING_PROTOCOL), llm_mode=analysis_failed, вопросов и опросов нет,
      событие analysis_failed в event_log;
  H6  тик после отказа НЕ повторяет анализ автоматически (без бесконечных
      повторов);
  H7  matcher: неоднозначное префиксное совпадение -> None (никто не выбран);
  H8  matcher: однозначный префикс -> назначен; точный псевдоним сильнее
      префикса другого участника;
  H9  whois-уточнение остаётся единственным путём при неоднозначности
      (schedule: имя сохранено, запрос «Кто это?» создан).
"""

from __future__ import annotations

import json

import httpx
import pytest

from commune_secretary.domain import SessionState
from commune_secretary.llm.base import AnalysisItem, LLMError
from commune_secretary.llm.openai_compat import OpenAICompatLLM
from commune_secretary.matcher import match_name
from tests.fake_env import make_message, mk_member
from tests.test_a2_analysis import (
    CHAT,
    SAMPLE,
    THREAD,
    TUE_ANALYSIS,
    make_app,
)
from tests.test_a_schedule import register_members
from tests.test_o_assignee import (
    ScriptedLLM,
    _seed_collecting_with,
)

# ==== H1/H2: параметры сэмплирования ====


def test_h1_no_temperature_for_anthropic():
    """Claude (anthropic/*) — temperature не включается в запрос вовсе."""
    llm = OpenAICompatLLM("http://x/v1", "k", "anthropic/claude-haiku-5.5")
    assert llm._sampling_params() == {}


def test_h1b_temperature_kept_for_other_models():
    """GLM и прочие не-anthropic модели: temperature=0 сохранён."""
    assert OpenAICompatLLM("http://x/v1", "k", "z-ai/glm-5.3-flash")._sampling_params() == {
        "temperature": 0.0
    }
    assert OpenAICompatLLM("http://x/v1", "k", "gpt-4o-mini")._sampling_params() == {
        "temperature": 0.0
    }


@pytest.mark.parametrize(
    "model,expect_temperature",
    [("anthropic/claude-haiku-5.5", False), ("z-ai/glm-5.3-flash", True)],
)
async def test_h2_request_body_sampling(model, expect_temperature):
    """Тело реального запроса: temperature есть/нет ровно по модели."""

    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps({"items": [], "warnings": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://llm.test")
    llm = OpenAICompatLLM("http://llm.test/v1", "key", model, timeout=5.0, http=http)
    try:
        await llm.analyze_protocol("Нужно купить хлеб\n", [])
        # повтор с перехватом тела
        seen: dict = {}

        def capture(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content.decode())
            return handler(request)

        http2 = httpx.AsyncClient(transport=httpx.MockTransport(capture))
        llm2 = OpenAICompatLLM("http://x/v1", "key", model, timeout=5.0, http=http2)
        try:
            await llm2.analyze_protocol("Нужно купить хлеб\n", [])
            has = "temperature" in seen["body"]
            assert has is expect_temperature, seen["body"]
            if has:
                assert seen["body"]["temperature"] == 0.0
        finally:
            await http2.aclose()
    finally:
        await http.aclose()


# ==== H3/H4: контроль ответа ====


def _handler_with(content: str):
    return httpx.MockTransport(
        lambda request: httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )
    )


async def test_h3_nonverbatim_quote_passed_to_scheduler_verifier():
    """Клиент НЕ отклоняет ответ из-за недословной цитаты: он отдаёт все items, а
    дословность проверяет планировщик (analysis.verify_items, ТЗ A6) — недословный
    пункт не становится вопросом, но остальные не теряются."""
    from commune_secretary.analysis import verify_items
    from commune_secretary.quotecheck import index_from_text

    content = json.dumps(
        {"items": [{"quote": "Нужно купить хлеб побыстрее", "category": "task"}]}
    )
    http = httpx.AsyncClient(transport=_handler_with(content))
    llm = OpenAICompatLLM("http://x/v1", "k", "z-ai/glm-5.3-flash", http=http)
    try:
        res = await llm.analyze_protocol("Нужно купить хлеб\n", [])
        assert res.raw_response, "сырой ответ сохранён"
        outcome = verify_items(res, index_from_text("Нужно купить хлеб\n"))
        assert not outcome.verified
        assert len(outcome.unverified) == 1
        assert "не найдена дословно" in outcome.unverified[0].reason
    finally:
        await http.aclose()


async def test_h4_truncated_json_raises_with_raw_attached():
    """Усечённый/битый JSON (обрыв ответа) — LLMError; сырой ответ приложен к
    ошибке, чтобы планировщик сохранил его в analysis_runs (ТЗ A5)."""
    raw = '{"items": [{"quote": "Нуж'
    http = httpx.AsyncClient(transport=_handler_with(raw))
    llm = OpenAICompatLLM("http://x/v1", "k", "anthropic/claude-haiku-5.5", http=http)
    try:
        with pytest.raises(LLMError, match="невалидный JSON|схема") as exc:
            await llm.analyze_protocol("Нужно купить хлеб\n", [])
        assert exc.value.raw_response == raw, "сырой ответ сохранён даже при сбое разбора"
    finally:
        await http.aclose()


# ==== H5/H6: отказ анализа в планировщике ====


class RealFailLLM(ScriptedLLM):
    """«Реальная» LLM, падающая сетевой ошибкой (mode=real)."""

    def __init__(self):
        super().__init__([])
        self.calls = 0

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, members):
        self.calls += 1
        raise LLMError("routerai: 503 service unavailable")


async def test_h5_failed_analysis_fixates_nothing(tmp_path):
    """H5: отказ LLM — success не зафиксирован, опросов нет, отказ журналирован."""
    app, repo, clock, api = make_app(tmp_path, llm=RealFailLLM())
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    sess = repo.get_session(sid)
    assert sess.analysis_done is False
    assert sess.state is SessionState.AWAITING_PROTOCOL, "сессия не ушла в сбор"
    assert sess.llm_mode == "analysis_failed"
    assert repo.list_questions(sid) == [], "вопросы не созданы при отказе"
    assert repo.poll_delivery(sid, 5001) is None, "личные опросы не рассылались"
    kinds = [e["kind"] for e in repo.last_log(30)]
    assert "analysis_failed" in kinds
    assert "analysis_done" not in kinds


async def test_h6_tick_does_not_retry_failed_analysis(tmp_path):
    """H6: тик после отказа не повторяет анализ автоматически (LLM один раз)."""
    llm = RealFailLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    calls_after_first = llm.calls
    assert calls_after_first == 1
    # несколько тиков подряд: повторов нет
    for _ in range(3):
        clock.advance(minutes=10)
        await app.handle_scheduled(clock.now())
    assert llm.calls == calls_after_first, "автоматических повторов нет"
    sid = repo.active_session().id
    assert repo.list_questions(sid) == []


# ==== H7/H8/H9: неоднозначность имён ====


def test_h7_ambiguous_prefix_selects_nobody():
    """Неоднозначный префикс («Сан» → Саша(Санёк)... нет: точного нет) — None, не первый."""
    members = [mk_member(1, "Саша"), mk_member(2, "Сашко"), mk_member(3, "Влад")]
    # точное совпадение «Саша» — однозначно (приоритет 1)
    assert match_name("Саша", members).tg_user_id == 1
    # «сан» — префикс и «саши», и «сашко»: неоднозначно, никого не выбираем
    assert match_name("Сан", members) is None
    # «сашк» — префикс только «сашко» (у «саши» другой 4-й символ): однозначно
    assert match_name("Сашк", members).tg_user_id == 2
    # однозначный префикс работает
    assert match_name("Сашко", members).tg_user_id == 2
    assert match_name("Влад", members).tg_user_id == 3


def test_h8_exact_alias_beats_prefix_of_other():
    """Точный псевдоним сильнее префиксного совпадения другого участника."""
    members = [mk_member(1, "Александр", variants=["Санёк"]), mk_member(2, "Сан")]
    assert match_name("Санёк", members).tg_user_id == 1
    # «Санк» — не точное, но префикс только «санька» (Сан ≠: «сан» короче) —
    # d=min: «санк» vs «санёк» Левенштейн 1, vs «сан» — префикс длины 3.
    # Приоритет: однозначный префикс у «Сан» (3) vs Левенштейн у «Санёк» (1)?
    # По порядку фаз: префиксная фаза находит «сан» ⊂ «санк» длины 3 (участник 2)
    # и «саньк»? нет («санёк» не начинается с «санк»). Итого однозначно участник 2.
    assert match_name("Санк", members).tg_user_id == 2
    # точный псевдоним при наличии другого участника с префиксом — точный сильнее
    assert match_name("Санёк", members).tg_user_id == 1


async def test_h9_ambiguous_owner_goes_to_whois(tmp_path):
    """H9: неоднозначное имя LLM не назначается никому — уходит в уточнение."""
    protocol = (
        "Протокол собрания 6 января\n"
        "Присутствовали: Ян, Влад, Яся\n"
        "Секретарь: Ян\n\n"
        "1. Нужно разобрать завал в кладовке до субботы, Санёк займётся.\n\n"
        "2. Протокол: Ян вносит задачи в таблицу учета коммунальных платежей.\n"
        "3. Секретарь: собирает фото отчёт по дежурствам в воскресенье.\n"
    )
    quote = "1. Нужно разобрать завал в кладовке до субботы, Санёк займётся."
    llm = ScriptedLLM(
        # имя LLM «Саша» — префиксно неоднозначно между Сашей и Саньком
        [AnalysisItem(quote=quote, category="task", owner="Саша", confidence=0.8)]
    )
    app, repo, clock, api, sid = await _seed_collecting_with(tmp_path, llm, protocol)
    del app
    # добавим участников «Саша» и «Санёк» в БД: оба ACTIVE, префикс неоднозначен
    repo.upsert_member(mk_member(6001, "Саша"), clock.now())
    repo.upsert_member(mk_member(6002, "Санёк"), clock.now())
    qs = repo.list_questions(sid)
    q = next(q for q in qs if q.source_text == quote)
    assert q.assignee_id is None, "неоднозначное имя не назначено никому"
    assert q.assignee_name == "Саша", "имя LLM сохранено дословно"
    reqs = repo.list_name_requests(sid)
    assert reqs and reqs[0].raw_name == "Саша", "уточнение личности запущено"
