"""Регрессии трёх дефектов независимого ревью v0.1.1.

Покрытие (пункт 4 требований):
  X01 интеграция с РЕАЛЬНЫМ OpenAICompatLLM поверх httpx.MockTransport: один
      HTTP-запрос; ответ с одной точной цитатой, одной whitespace-вариантной и
      одной выдуманной -> partial, 2 подтверждённых, 1 в реестре, сырой ответ
      сохранён, опросы только подтверждённым, повторных вызовов модели нет;
  X02 битый JSON: сырой ответ СОХРАНЁН в analysis_runs при state=failed;
  X03 два самостоятельных поручения из одного абзаца (общая цитата) не удаляются;
  X04 одинаковый текст из РАЗНЫХ сообщений — два вопроса (не схлопывается);
  X05 неоднозначный диапазон (цитата встречается несколько раз) -> не «первое
      совпадение», а реестр неподтверждённых на административную проверку;
  X06 повторный анализ: старые ответы/назначения целы, неоднозначный новый
      пункт уходит в реестр, повторных опросов нет;
  X07 merge_analysis: тот же диапазон + иная суть -> ambiguous (не вставлен);
  X08 merge_analysis: тот же текст из другого сообщения -> новый вопрос.

Никакой сети: только FakeApi, FakeClock, MockTransport и tmp-SQLite.
"""

from __future__ import annotations

import json

import httpx
import pytest

from commune_secretary.analysis import (
    RUN_FAILED,
    RUN_PARTIAL,
    verify_items,
)
from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.domain import Category, SessionState, Status
from commune_secretary.llm.base import AnalysisItem, ClassificationResult
from commune_secretary.llm.mock import MockLLM
from commune_secretary.llm.openai_compat import OpenAICompatLLM
from commune_secretary.quotecheck import CorpusIndex, index_from_text
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, make_message
from tests.test_a_schedule import register_members

CHAT = -1002000
THREAD = 55
ADMIN = 5001
USER = 5002
CYCLE_START = msk(2026, 1, 6, 22, 0, 5)
TUE_ANALYSIS = msk(2026, 1, 13, 12, 0)

PROTO = """Протокол собрания 6 января
Присутствовали: Ян, Влад, Марк
Секретарь: Ян

1. Нужно купить хлеб в магазине до пятницы — Ян занимается закупкой.

2. Надо починить кран в ванной комнате — Влад делает ремонт.
"""


class _ScriptedLLM(MockLLM):
    """Детерминированная выдача заранее заданных ответов (по одному на вызов)."""

    def __init__(self, responses: list[ClassificationResult]):
        super().__init__()
        self.responses = list(responses)
        self.calls = 0

    async def analyze_protocol(self, text, members):
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return self.responses[idx]


def _make_app(tmp_path, llm, admin_user_id=None) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(CYCLE_START)
    api = FakeApi()
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "x.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="http://llm.test/v1",
        llm_api_key="",
        llm_model="test-model",
        llm_timeout=30,
        use_rich="off",
        live_confirmed=False,
        log_level="ERROR",
        admin_user_id=admin_user_id,
    )
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, llm)
    return app, repo, clock, api


async def _seed_auto(tmp_path, llm, protocol: str = PROTO):
    """Автоматический анализ: сессия -> протокол -> вт 12:00."""
    app, repo, clock, api = _make_app(tmp_path, llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(
        make_message(protocol, user_id=USER, chat_id=CHAT, thread_id=THREAD, message_id=200)
    )
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    return app, repo, clock, api, repo.active_session().id


def _cmd(text: str, uid: int, update_id: int) -> dict:
    return make_message(
        text,
        user_id=uid,
        chat_id=CHAT,
        thread_id=THREAD,
        message_id=update_id % 100000,
        update_id=update_id,
    )


def _client(handler) -> tuple[OpenAICompatLLM, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://llm.test")
    llm = OpenAICompatLLM(
        "http://llm.test/v1", "secret-key", "test-model", timeout=5.0, http=http
    )
    return llm, http


# ==== X01: интеграция с реальным клиентом (один запрос, partial, опросы) ====


async def test_x01_real_llm_partial_verified_raw_and_polls(tmp_path):
    """Реальный OpenAICompatLLM поверх MockTransport: один запрос на весь разбор.

    Ответ: точная цитата (verified), whitespace-вариант (recovered), выдуманная
    (unverified) -> state=partial; вопросы только по подтверждённым, опросы
    только их ответственным, сырой ответ сохранён, повторных вызовов нет.
    """
    requests: list[httpx.Request] = []
    sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        content = json.dumps(
            {
                "items": [
                    {
                        "quote": "Нужно купить хлеб в магазине до пятницы",
                        "category": "task",
                        "owner": "Ян",
                    },
                    {
                        # отличается ТОЛЬКО пробелами -> recovered
                        "quote": "Надо   починить кран в ванной комнате",
                        "category": "task",
                        "owner": "Влад",
                    },
                    {
                        "quote": "Такого текста в протоколе нет вообще",
                        "category": "task",
                        "owner": "Марк",
                    },
                ]
            }
        )
        sent["content"] = content
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm, http = _client(handler)
    try:
        app, repo, clock, _api, sid = await _seed_auto(tmp_path, llm)
        assert len(requests) == 1, "ровно один HTTP-запрос на весь разбор"
        assert repo.get_session(sid).analysis_done is True

        run = repo.latest_analysis_run(sid)
        assert run["state"] == RUN_PARTIAL
        assert run["raw_response"], "сырой ответ модели сохранён"
        assert run["raw_response"] == sent["content"], "сохранён именно сырой ответ HTTP"

        qs = repo.list_questions(sid)
        assert len(qs) == 2, "подтверждённые пункты стали вопросами"
        assert repo.count_unverified_items(sid) == 1, "выдуманная цитата — в реестре"
        for q in qs:
            assert "  " not in q.source_text, "source_text — дословный фрагмент исходника"

        # опросы получили ТОЛЬКО ответственные подтверждённых задач
        assert repo.poll_delivery(sid, 5001) is not None, "Ян опрошен"
        assert repo.poll_delivery(sid, 5002) is not None, "Влад опрошен"
        assert repo.poll_delivery(sid, 5004) is None, "Марк (неподтверждённый) не опрошен"

        # дополнительный тик НЕ вызывает модель повторно
        clock.advance(minutes=10)
        await app.handle_scheduled(clock.now())
        assert len(requests) == 1, "повторного вызова модели нет"
    finally:
        await http.aclose()


# ==== X02: битый JSON — сырой ответ сохранён при отказе ====


async def test_x02_corrupted_json_raw_saved_on_failed(tmp_path):
    """Сбой разбора JSON после успешного HTTP: raw_response НЕ теряется."""
    raw = '{"items": [{"quote": "Нужно купить хлеб в магазине до пятницы", "category": "task"}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": raw}}]})

    llm, http = _client(handler)
    try:
        _app, repo, _clock, _api, sid = await _seed_auto(tmp_path, llm)
        sess = repo.get_session(sid)
        assert sess.analysis_done is False
        assert sess.llm_mode == "analysis_failed"
        run = repo.latest_analysis_run(sid)
        assert run["state"] == RUN_FAILED
        assert run["raw_response"] == raw, "сырой ответ сохранён даже при сбое разбора"
        assert repo.list_questions(sid) == [], "из недостоверного ответа вопросы не создаются"
        assert repo.poll_delivery(sid, 5001) is None, "опросов нет"
    finally:
        await http.aclose()


# ==== X03: два самостоятельных поручения из одного абзаца ====


def test_x03_same_quote_two_different_actions_both_verified():
    """Общая цитата у двух содержательно разных пунктов не повод удалять один."""
    text = "1. Нужно купить хлеб и починить кран — Ян и Влад.\n"
    quote = "Нужно купить хлеб и починить кран"
    res = ClassificationResult(
        items=[
            AnalysisItem(quote=quote, category="task", owner="Ян"),
            AnalysisItem(quote=quote, category="task", owner="Влад"),
        ]
    )
    out = verify_items(res, index_from_text(text))
    assert len(out.verified) == 2, "два самостоятельных поручения сохранены"
    assert out.duplicates == [], "это не дубль ответа модели"
    assert out.unverified == []
    assert out.state == "complete"


async def test_x03b_scheduler_keeps_two_actions_one_paragraph(tmp_path):
    """Планировщик создаёт ДВА вопроса по двум разным поручениям из одного абзаца."""
    protocol = (
        "Протокол собрания 6 января\n"
        "Присутствовали: Ян, Влад\n"
        "Секретарь: Ян\n\n"
        "1. Нужно купить хлеб и починить кран — Ян и Влад.\n"
    )
    quote = "Нужно купить хлеб и починить кран"
    llm = _ScriptedLLM(
        [
            ClassificationResult(
                items=[
                    AnalysisItem(quote=quote, category="task", owner="Ян"),
                    AnalysisItem(quote=quote, category="task", owner="Влад"),
                ],
                model="scripted",
            )
        ]
    )
    _app, repo, _clock, _api, sid = await _seed_auto(tmp_path, llm, protocol)
    qs = repo.list_questions(sid)
    assert len(qs) == 2, "оба поручения стали вопросами"
    assert {q.assignee_id for q in qs} == {5001, 5002}


# ==== X04: одинаковый текст из РАЗНЫХ сообщений — разные вопросы ====


def test_x04_same_text_different_messages_not_collapsed():
    """Идентичность включает id сообщения: один и тот же текст — два вопроса."""
    a = "1. Нужно купить хлеб в магазине до пятницы."
    b = "2. Нужно купить хлеб в магазине до пятницы."
    index = CorpusIndex([("100", a), ("101", b)])
    quote = "Нужно купить хлеб в магазине до пятницы."
    res = ClassificationResult(
        items=[
            AnalysisItem(quote=quote, category="task", owner="Ян", source_message_id="100"),
            AnalysisItem(quote=quote, category="task", owner="Ян", source_message_id="101"),
        ]
    )
    out = verify_items(res, index)
    assert len(out.verified) == 2, "совпадение текста не схлопывает вопросы"
    assert {v.message_id for v in out.verified} == {"100", "101"}
    assert out.duplicates == []
    assert out.unverified == []


# ==== X05: неоднозначный диапазон -> административная проверка ====


def test_x05_ambiguous_quote_is_not_guessed():
    """Цитата встречается несколько раз: первое вхождение не выбирается молча."""
    text = "1. Нужно купить хлеб.\n\n2. Нужно купить хлеб.\n"
    res = ClassificationResult(
        items=[AnalysisItem(quote="Нужно купить хлеб.", category="task", owner="Ян")]
    )
    out = verify_items(res, index_from_text(text))
    assert out.verified == [], "неоднозначный пункт не становится вопросом сам"
    assert len(out.unverified) == 1
    assert out.unverified[0].ambiguous is True
    assert out.ambiguous, "пункт поднят как неоднозначный"
    assert "нескольких местах" in out.unverified[0].reason
    assert out.state == RUN_FAILED


async def test_x05b_ambiguous_item_routed_to_admin_registry(tmp_path):
    """Планировщик: неоднозначный пункт уходит в реестр, вопросов и опросов нет."""
    protocol = (
        "Протокол собрания 6 января\n"
        "Присутствовали: Ян\n"
        "Секретарь: Ян\n\n"
        "1. Нужно купить хлеб.\n\n"
        "2. Нужно купить хлеб.\n"
    )
    llm = _ScriptedLLM(
        [
            ClassificationResult(
                items=[AnalysisItem(quote="Нужно купить хлеб.", category="task", owner="Ян")],
                model="scripted",
            )
        ]
    )
    _app, repo, _clock, _api, sid = await _seed_auto(tmp_path, llm, protocol)
    assert repo.list_questions(sid) == []
    assert repo.count_unverified_items(sid) == 1
    row = repo.list_unverified_items(sid)[0]
    assert "нескольких местах" in row["reason"]
    assert repo.poll_delivery(sid, 5001) is None, "неоднозначный пункт не опрашивается"
    assert repo.latest_analysis_run(sid)["state"] == RUN_FAILED


# ==== X06: повторный анализ — старые ответы целы, неоднозначное -> реестр ====


async def test_x06_reanalysis_keeps_answers_routes_ambiguity(tmp_path):
    """Повторный анализ: прежний ответ не теряется, спорный пункт — на проверку."""
    quote = "Нужно купить хлеб в магазине до пятницы"
    proto1 = (
        "Протокол собрания 6 января\n"
        "Присутствовали: Ян, Влад\n"
        "Секретарь: Ян\n\n"
        "1. Нужно купить хлеб в магазине до пятницы — Влад.\n"
    )
    llm = _ScriptedLLM(
        [
            ClassificationResult(
                items=[AnalysisItem(quote=quote, category="task", owner="Влад")], model="s"
            ),
            ClassificationResult(
                items=[
                    # тот же фрагмент источника, но иная суть -> неоднозначно
                    AnalysisItem(quote=quote, category="decision", owner=None),
                    # новый самостоятельный пункт из нового сообщения
                    AnalysisItem(quote="Нужно полить цветы — Ян.", category="task", owner="Ян"),
                ],
                model="s",
            ),
        ]
    )
    app, repo, clock, _api = _make_app(tmp_path, llm, admin_user_id=ADMIN)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(_cmd(proto1, ADMIN, 800001))
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800002))
    sid = repo.active_session().id
    qs = repo.list_questions(sid)
    assert len(qs) == 1
    old = qs[0]
    assert old.assignee_id == 5002
    repo.update_question(old.id, status=Status.DONE, comment="сделано давно")
    before_attempts = repo.poll_delivery(sid, 5002)["attempts"]

    # новое сообщение корпуса + повторный анализ
    await app.handle_update(
        make_message("2. Нужно полить цветы — Ян.", user_id=ADMIN, chat_id=CHAT,
                     thread_id=THREAD, message_id=250)
    )
    clock.advance(hours=1)
    await app.handle_update(_cmd("/analyze", ADMIN, 800003))

    # прежний ответ и назначение сохранены
    fresh = repo.get_question(old.id)
    assert fresh is not None
    assert fresh.status is Status.DONE and fresh.comment == "сделано давно"
    assert fresh.assignee_id == 5002
    # неоднозначный пункт не стал вопросом, ушёл в реестр администратору
    assert repo.count_unverified_items(sid) == 1
    assert "неоднознач" in repo.list_unverified_items(sid)[0]["reason"]
    # новый самостоятельный пункт добавлен
    assert any("полить цветы" in q.source_text for q in repo.list_questions(sid))
    assert repo.latest_analysis_run(sid)["state"] == RUN_PARTIAL
    # повторных опросов Владу не было
    assert repo.poll_delivery(sid, 5002)["attempts"] == before_attempts


# ==== X07/X08: merge_analysis — идентичность по источнику, не по тексту ====


def _row(
    *,
    no: int,
    text: str,
    category: Category,
    message_id: str | None,
    start: int | None,
    end: int | None,
    assignee_id: int | None = None,
    assignee_name: str | None = None,
) -> dict:
    return {
        "local_no": no,
        "source_anchor": "block:1",
        "source_text": text,
        "category": category,
        "assignee_id": assignee_id,
        "assignee_name": assignee_name,
        "source_message_id": message_id,
        "quote_start": start,
        "quote_end": end,
    }


def _session(repo: Repo) -> int:
    s = repo.create_session(
        msk(2026, 1, 6, 22, 0),
        msk(2026, 1, 13, 21, 30),
        SessionState.COLLECTING,
        msk(2026, 1, 6, 22, 0),
    )
    return s.id


def test_x07_merge_same_range_diff_signature_is_ambiguous(tmp_path):
    """Тот же источник + иная суть при повторе: не вставляем — на проверку."""
    repo = Repo(connect(str(tmp_path / "m.db")))
    sid = _session(repo)
    at = msk(2026, 1, 6, 22, 0)
    old = _row(
        no=1, text="Нужно купить хлеб", category=Category.TASK,
        message_id="200", start=10, end=27, assignee_id=5002, assignee_name="Влад",
    )
    repo.commit_analysis(sid, [old], {"analysis_done": True}, at=at)
    q = repo.list_questions(sid)[0]
    repo.update_question(q.id, status=Status.DONE, comment="готово")

    ambiguous = _row(
        no=2, text="Нужно купить хлеб", category=Category.DECISION,
        message_id="200", start=10, end=27,
    )
    fresh = _row(
        no=3, text="Полить цветы", category=Category.TASK,
        message_id="201", start=0, end=11, assignee_id=5001, assignee_name="Ян",
    )
    res = repo.merge_analysis(sid, [ambiguous, fresh], {"analysis_done": True}, at=at)
    assert len(res["ambiguous"]) == 1, "неоднозначный пункт не вставлен"
    assert res["created"] == 1 and res["kept"] == 0
    kept = repo.get_question(q.id)
    assert kept.status is Status.DONE and kept.comment == "готово"
    assert len(repo.list_questions(sid)) == 2


def test_x08_merge_same_text_other_message_is_new_question(tmp_path):
    """Одинаковый текст из ДРУГОГО сообщения при повторе — новый вопрос."""
    repo = Repo(connect(str(tmp_path / "m2.db")))
    sid = _session(repo)
    at = msk(2026, 1, 6, 22, 0)
    text = "Нужно купить хлеб"
    old = _row(
        no=1, text=text, category=Category.TASK,
        message_id="200", start=10, end=27, assignee_id=5002, assignee_name="Влад",
    )
    repo.commit_analysis(sid, [old], {"analysis_done": True}, at=at)
    # тот же текст, но другое сообщение: идентичность иная -> добавляется
    other = _row(
        no=2, text=text, category=Category.TASK,
        message_id="201", start=5, end=22, assignee_id=5001, assignee_name="Ян",
    )
    res = repo.merge_analysis(sid, [other], {"analysis_done": True}, at=at)
    assert res["created"] == 1 and res["kept"] == 0
    assert res["ambiguous"] == []
    qs = repo.list_questions(sid)
    assert len(qs) == 2
    assert {q.source_message_id for q in qs} == {"200", "201"}


# ==== защита от вакуумных проверок ====


def test_x09_unverified_rows_do_not_become_questions_directly():
    """Санитарная проверка контракта: unverified НИКОГДА не в verified."""
    res = ClassificationResult(
        items=[
            AnalysisItem(quote="Нужно купить хлеб в магазине до пятницы", category="task"),
            AnalysisItem(quote="Выдуманная строка", category="task"),
        ]
    )
    out = verify_items(res, index_from_text(PROTO))
    assert [v.item.quote for v in out.verified] == [
        "Нужно купить хлеб в магазине до пятницы"
    ]
    assert [u.item.quote for u in out.unverified] == ["Выдуманная строка"]
    assert out.state == RUN_PARTIAL


@pytest.mark.parametrize(
    "model,expected_owner",
    [("test-model", "Ян"), ("z-ai/glm-5.3-flash", "Ян")],
)
async def test_x10_model_name_preserved(model, expected_owner):
    """Клиент проставляет model и не подменяет подтверждённого ответственного."""
    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "items": [
                    {
                        "quote": "Нужно купить хлеб в магазине до пятницы",
                        "category": "task",
                        "owner": expected_owner,
                    }
                ]
            }
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://llm.test")
    llm = OpenAICompatLLM("http://llm.test/v1", "k", model, timeout=5.0, http=http)
    try:
        res = await llm.analyze_protocol(PROTO, [])
        assert res.model == model
        assert res.items[0].owner == expected_owner
        assert res.raw_response
    finally:
        await http.aclose()
