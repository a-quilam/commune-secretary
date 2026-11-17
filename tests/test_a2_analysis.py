"""Задача A: LLM-анализ ПОЛНОГО текста протокола одним вызовом.

Контракт: модель сама определяет границы вопросов; Python не режет текст до
модели и не делает пред-анализ — только валидация ответа (схема, обязательные
поля, дословность цитат), матчинг имён и восстановление якорей block:<i>.

Проверки A1–A12:
  A1  схема ответа: quote-основанные items, category/owner/confidence;
  A2  mock и real клиенты реализуют analyze_protocol (единый LLMClient);
  A3  реальный клиент шлёт ПОЛНЫЙ текст одним сообщением (нет python-нарезки);
  A4  недословная цитата отбрасывается с warning (клиент и планировщик);
  A5  цитата-якорь: locate_quote восстанавливает block:<i> из цитаты;
  A6  run_analysis создаёт вопросы с source_text = quote (дословно);
  A7  run_analysis НЕ передаёт модели нарезанные блоки (шпион-LLM);
  A8  сбой real-LLM -> громкий mock_fallback (llm_mode журналируется);
  A9  LLM назначает владельцем незарегистрированное имя из текста —
      whois-механизм работает (assignee_name, запрос «Кто это?»);
  A10 идемпотентность: повторный run_analysis не дублирует вопросы;
  A11 модель обязана вернуть обязательные поля: без quote/категории — LLMError;
  A12 реальные Golden-вопросы: mock-анализ полного текста согласован с
      ручной разметкой (категории не потерялись при смене контракта).
"""

from __future__ import annotations

import json

import httpx
import pytest

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.domain import Member, SessionState
from commune_secretary.llm.base import (
    AnalysisItem,
    ClassificationResult,
    LLMError,
    MemberRef,
    members_to_refs,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.llm.openai_compat import OpenAICompatLLM
from commune_secretary.parser import extract_blocks, locate_quote
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, make_message
from tests.fixtures.golden_questions import GOLDEN
from tests.test_a_schedule import MEMBERS, register_members

CHAT = -1002000
THREAD = 55
TUE_ANALYSIS = msk(2026, 1, 13, 12, 0)

SAMPLE = """Протокол собрания 6 января
Присутствовали: Ян, Влад, Яся, Марк, Лиза
Секретарь: Ян

1. Нужно купить хлеб в магазине до пятницы — Ян занимается закупкой продуктов на неделю.

2. Надо починить кран в ванной комнате — Влад делает ремонт сантехники в свободное время.

3. Гости из Питера в пятницу: пускаем их в Подвал или нет? Голосуем?
"""


def make_app(tmp_path, llm=None) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(msk(2026, 1, 6, 22, 0, 5))
    api = FakeApi()
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "a.db"),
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


async def seed_collecting(tmp_path, llm=None, protocol: str = SAMPLE):
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(protocol, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    return app, repo, clock, api, sid


def _refs() -> list[MemberRef]:
    return members_to_refs(
        [Member(tg_user_id=uid, display_name=name) for uid, name in MEMBERS]
    )


# ==== A1: схема ответа — quote-основанные items ====


async def test_a1_analysis_items_are_quote_based(tmp_path):
    """items ссылаются на текст цитатами, а не индексами блоков; якорь выводим."""
    app, repo, clock, api, sid = await seed_collecting(tmp_path)
    del app, api
    qs = repo.list_questions(sid)
    assert qs, "вопросы созданы"
    for q in qs:
        assert q.source_text, "source_text не пуст"
        assert q.source_text in SAMPLE, "source_text — дословная цитата из оригинала"
        m = locate_quote(SAMPLE, q.source_text)
        assert m is not None
        assert q.source_anchor == f"block:{m}", "якорь = позиция цитаты в разбиении"
        assert q.category.value in {"task", "decision", "discussion"}


# ==== A2: единый интерфейс analyze_protocol ====


async def test_a2_llm_client_contract_is_analyze_protocol():
    """И mock, и real реализуют analyze_protocol; classify_blocks больше нет."""
    assert hasattr(MockLLM(), "analyze_protocol")
    client = OpenAICompatLLM("http://x/v1", "k", "m")
    assert hasattr(client, "analyze_protocol")
    assert not hasattr(MockLLM(), "classify_blocks"), "старый блок-контракт удалён"
    import inspect

    from commune_secretary.llm.base import LLMClient

    params = list(inspect.signature(LLMClient.analyze_protocol).parameters)
    assert "text" in params and "members" in params, "контракт: (text, members)"

    # ClassificationResult валидируется только с quote
    res = ClassificationResult(
        items=[AnalysisItem(quote="Нужно купить хлеб", category="task", confidence=0.9)]
    )
    assert res.items[0].quote == "Нужно купить хлеб"


# ==== A3: реальный клиент шлёт полный текст одним сообщением ====


def _client_with(handler) -> tuple[OpenAICompatLLM, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://llm.test")
    llm = OpenAICompatLLM("http://llm.test/v1", "secret-key", "test-model", timeout=5.0, http=http)
    return llm, http


async def test_a3_real_client_sends_full_text_single_call():
    """ОДИН chat/completions вызов; user-сообщение содержит весь протокол;
    нет python-маркеров блоков ([0], [1]) и пред-анализа."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content.decode())
        content = json.dumps(
            {"items": [{"quote": "Нужно купить хлеб", "category": "task", "owner": "Ян"}]}
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm, http = _client_with(handler)
    try:
        text = "Шапка\n\n1. Нужно купить хлеб\n\n2. Обсудим ремонт\n"
        res = await llm.analyze_protocol(text, _refs())
        assert res.model == "test-model"
        assert [i.quote for i in res.items] == ["Нужно купить хлеб"]
    finally:
        await http.aclose()
    body = seen["body"]
    assert len(body["messages"]) == 2, "system + user: один вызов, без промежуточных шагов"
    user_msg = body["messages"][1]["content"]
    for frag in ("Шапка", "Нужно купить хлеб", "Обсудим ремонт"):
        assert frag in user_msg, f"полный текст уходит модели: {frag!r}"
    assert "[0]" not in user_msg and "[1]" not in user_msg, "нет нарезки на блоки"
    # участники с вариантами имён присутствуют в запросе
    assert "Ян" in user_msg and "Влад" in user_msg


# ==== A4: недословная цитата — клиент отдаёт все items, верификация у планировщика ====


async def test_a4_nonverbatim_quote_client_passes_all_items_to_scheduler():
    """Клиент отвечает только за схему: НЕ отбрасывает items и НЕ отклоняет
    ответ целиком. Проверку цитат делает планировщик (analysis.verify_items),
    который отделяет подтверждённые пункты от неподтверждённых (ТЗ A6)."""

    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "items": [
                    {"quote": "Нужно купить хлеб быстрее", "category": "task"},  # дописал слово
                    {"quote": "Нужно купить хлеб", "category": "task"},  # дословно
                ]
            }
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    from commune_secretary.analysis import verify_items
    from commune_secretary.quotecheck import index_from_text

    llm, http = _client_with(handler)
    try:
        res = await llm.analyze_protocol("Нужно купить хлеб\n", _refs())
        # клиент вернул ОБА пункта: фильтрация — не его задача
        assert [i.quote for i in res.items] == ["Нужно купить хлеб быстрее", "Нужно купить хлеб"]
        assert res.raw_response, "сырой ответ сохранён клиентом"
        assert res.model == "test-model"
        outcome = verify_items(res, index_from_text("Нужно купить хлеб\n"))
        assert [v.item.quote for v in outcome.verified] == ["Нужно купить хлеб"]
        assert [u.item.quote for u in outcome.unverified] == ["Нужно купить хлеб быстрее"]
        assert outcome.state == "partial", "часть подтверждена, часть — нет"
    finally:
        await http.aclose()


async def test_a4b_scheduler_skips_nonverbatim_items(tmp_path):
    """Планировщик не создаёт вопрос по цитате, которой нет в протоколе."""

    class FabricatorLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            res = await super().analyze_protocol(text, members)
            extra = AnalysisItem(
                quote="Такой строки в протоколе нет вообще", category="task", owner=None
            )
            return res.model_copy(update={"items": [*res.items, extra]})

    app, repo, clock, api, sid = await seed_collecting(tmp_path, llm=FabricatorLLM())
    del app, api
    for q in repo.list_questions(sid):
        assert q.source_text in SAMPLE, "выдуманный текст не стал вопросом"


# ==== A5: locate_quote восстанавливает якоря ====


def test_a5_locate_quote_anchor_roundtrip():
    anchor = locate_quote(SAMPLE, "Нужно купить хлеб")
    assert anchor is not None and SAMPLE.splitlines()  # якорь найден
    blocks = extract_blocks(SAMPLE)
    assert blocks[anchor].text.startswith("1. Нужно купить хлеб")
    # цитата внутри многострочного блока тоже якорится
    multiline = "1. Первый пункт\n   продолжение пункта\n"
    assert locate_quote(multiline, "продолжение пункта") == 0
    # не найдено -> None
    assert locate_quote(SAMPLE, "нет такой строки") is None
    assert locate_quote(SAMPLE, "") is None
    assert locate_quote("", "хлеб") is None


# ==== A6: run_analysis: source_text = цитата, вопросы по категориям ====


async def test_a6_questions_from_full_text_analysis(tmp_path):
    app, repo, clock, api, sid = await seed_collecting(tmp_path)
    del app, api
    session = repo.get_session(sid)
    assert session.state is SessionState.COLLECTING
    assert session.analysis_done is True
    qs = repo.list_questions(sid)
    assert len(qs) == 3, "все три содержательных пункта стали вопросами"
    texts = [q.source_text for q in qs]
    assert any("купить хлеб" in t for t in texts)
    assert any("починить кран" in t for t in texts)
    cats = {q.source_text: q.category.value for q in qs}
    assert any(v == "decision" for v in cats.values()), "голосование про Подвал — decision"
    owners = {q.assignee_name for q in qs}
    assert "Ян" in owners and "Влад" in owners
    # опросы разосланы владельцам
    for uid, _name in MEMBERS:
        delivery = repo.poll_delivery(sid, uid)
        if uid in (5001, 5002):
            assert delivery is not None and delivery["status"] == "sent", uid
        else:
            assert delivery is None or delivery["status"] != "sent", "без задач опроса нет"


# ==== A7: модели не уходят нарезанные блоки ====


class SpyLLM(MockLLM):
    """Запоминает аргументы analyze_protocol."""

    def __init__(self):
        super().__init__()
        self.calls: list[tuple[str, list[MemberRef]]] = []

    async def analyze_protocol(self, text, members):
        self.calls.append((text, members))
        return await super().analyze_protocol(text, members)


# ==== A7: модели не уходят нарезанные блоки ====


async def test_a7b_scheduler_calls_llm_once_with_full_text(tmp_path):
    app, repo, clock, api = make_app(tmp_path, llm=SpyLLM())
    spy: SpyLLM = app.flow.llm  # type: ignore[assignment]
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    assert len(spy.calls) == 1, "ровно один вызов LLM"
    text, refs = spy.calls[0]
    assert SAMPLE in text, "модели ушёл ПОЛНЫЙ исходный текст (в корпусе с границами)"
    assert text.count(SAMPLE) == 1, "текст не задвоен"
    assert refs and {r.display_name for r in refs} == {n for _uid, n in MEMBERS}
    sid = repo.active_session().id
    assert repo.list_questions(sid), "вопросы созданы"


# ==== A8: сбой real-LLM -> анализ не фиксирован, опросов нет ====


async def test_a8_llm_failure_no_silent_fallback(tmp_path):
    """Отказ LLM — честный провал: success не зафиксирован, опросы не ушли,
    отказ журналирован (никаких молчаливых подмен ответа)."""

    class RealFailLLM(MockLLM):
        @property
        def mode(self):
            return "real"

        async def analyze_protocol(self, text, members):
            raise LLMError("routerai: 503 service unavailable")

    app, repo, clock, api = make_app(tmp_path, llm=RealFailLLM())
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(SAMPLE, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())  # tick глотает отказ, но журналирует
    sid = repo.active_session().id
    session = repo.get_session(sid)
    assert session.analysis_done is False, "успех анализа не зафиксирован"
    assert session.state is SessionState.AWAITING_PROTOCOL
    assert session.llm_mode == "analysis_failed", "отказ журналирован в llm_mode"
    assert repo.list_questions(sid) == [], "вопросы не созданы"
    kinds = [e["kind"] for e in repo.last_log(20)]
    assert "analysis_failed" in kinds and "analysis_done" not in kinds


# ==== A9: незарегистрированное имя -> whois-механизм ====


async def test_a9_unregistered_owner_keeps_name_and_triggers_whois(tmp_path):
    protocol = (
        "Протокол собрания 6 января\n"
        "Присутствовали: Ян, Влад, Яся\n"
        "Секретарь: Ян\n\n"
        "1. Нужно разобрать завал в кладовке до субботы, Гоша займётся.\n\n"
        "2. Протокол: Ян вносит задачи в таблицу учета коммунальных платежей.\n"
        "3. Секретарь: собирает фото отчёт по дежурствам в воскресенье.\n"
    )

    class GoshaLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            res = await super().analyze_protocol(text, members)
            items = [
                i.model_copy(update={"owner": "Гоша", "owner_candidates": []}) for i in res.items
            ]
            return res.model_copy(update={"items": items})

    app, repo, clock, api, sid = await seed_collecting(
        tmp_path, llm=GoshaLLM(), protocol=protocol
    )
    q = next(q for q in repo.list_questions(sid) if "завал в кладовке" in q.source_text)
    assert q.assignee_id is None, "Гоша не зарегистрирован — id не выдуман"
    assert q.assignee_name == "Гоша", "имя сохранено дословно"
    # whois-запрос создан и доставлен свободному участнику
    reqs = repo.list_name_requests(sid)
    assert len(reqs) == 1 and reqs[0].raw_name == "Гоша"
    delivered = [
        uid
        for uid in (5002, 5003, 5004)
        if any("Кто такой" in c.payload["text"] for c in api.messages(uid, "sendMessage"))
    ]
    assert delivered, "свободный участник получил whois"


# ==== A10: идемпотентность анализа ====


async def test_a10_repeated_analysis_no_duplicates(tmp_path):
    app, repo, clock, api, sid = await seed_collecting(tmp_path)
    del api
    n_first = len(repo.list_questions(sid))
    again = await app.flow.run_analysis(repo.get_session(sid), clock.now())
    assert again.get("skipped") == "already_done"
    assert len(repo.list_questions(sid)) == n_first, "дублей нет"


# ==== A11: невалидный ответ модели -> LLMError ====


async def test_a11_missing_required_fields_is_llm_error():
    for bad in (
        {"items": [{"category": "task"}]},  # нет quote
        {"items": [{"quote": "текст"}]},  # нет category
        {"items": "не список"},
        {},
    ):

        def handler(request: httpx.Request, _bad=bad) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(_bad)}}]})

        llm, http = _client_with(handler)
        try:
            with pytest.raises(LLMError):
                await llm.analyze_protocol("Нужно купить хлеб\n", _refs())
        finally:
            await http.aclose()


# ==== A12: Golden-разметка согласована с новым контрактом ====


async def test_a12_golden_questions_survive_contract_change():
    """30 золотых вопросов: mock на полном тексте даёт те же категории."""
    llm = MockLLM()
    text = "\n\n".join(g["text"] for g in GOLDEN)
    res = await llm.analyze_protocol(text, _refs())
    got: dict[int, str] = {}
    for it in res.items:
        for i, g in enumerate(GOLDEN):
            if it.quote == g["text"].strip() or it.quote in g["text"]:
                got[i] = it.category.value
                break
    assert len(got) == len(GOLDEN), "все 30 вопросов найдены"
    wrong = [
        f"#{i}: ожидалось {g['expected']!r}, получено {got.get(i)!r}"
        for i, g in enumerate(GOLDEN)
        if got.get(i) != g["expected"]
    ]
    assert not wrong, f"расхождения с ручной разметкой: {wrong}"
