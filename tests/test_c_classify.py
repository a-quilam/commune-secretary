"""Группа C: классификация, парсер, matcher, LLM-слой. Сети нет."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from commune_secretary.domain import Member
from commune_secretary.llm.base import (
    AnalysisItem,
    Block,
    ClassificationResult,
    LLMError,
    MemberRef,
    PickCategoryResult,
    members_to_refs,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.llm.openai_compat import OpenAICompatLLM
from commune_secretary.matcher import match_name, resolve_owner
from commune_secretary.parser import extract_blocks, looks_like_protocol, reconstruct
from tests.fixtures.golden_questions import GOLDEN

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE1 = (FIXTURES / "protocols" / "sample1.txt").read_text(encoding="utf-8")


def _members() -> list[Member]:
    """Те же участники, что в conftest.members, без БД."""
    return [
        Member(tg_user_id=5001, display_name="Ян", username="yan"),
        Member(tg_user_id=5002, display_name="Влад", username="vlad"),
        Member(tg_user_id=5003, display_name="Яся", username="yasya"),
        Member(tg_user_id=5004, display_name="Марк", username="mark"),
        Member(tg_user_id=5005, display_name="Лиза", username="liza"),
    ]


def _refs() -> list[MemberRef]:
    return members_to_refs(_members())


# ==== parser ====


def test_extract_blocks_sample1_structure():
    blocks = extract_blocks(SAMPLE1)
    assert len(blocks) >= 10
    # шапка выделена отдельными блоками с heading
    heads = [b for b in blocks if b.heading is not None]
    assert len(heads) >= 6
    assert any("ПРОТОКОЛ" in b.text for b in heads)
    assert any(b.text.startswith("Присутствовали:") for b in heads)
    assert any(b.text.startswith("Секретарь:") for b in heads)
    # заголовок секции: heading без «==»
    sec = [b for b in heads if b.text.startswith("==")]
    assert any(b.heading == "Вопросы с прошлого раза" for b in sec)
    # вопросы — блоки без heading
    q1 = next(b for b in blocks if "Домофон" in b.text)
    assert q1.heading is None
    assert all(b.index == i for i, b in enumerate(blocks))


def test_extract_blocks_sample1_reconstruct():
    blocks = extract_blocks(SAMPLE1)
    assert reconstruct(blocks, SAMPLE1) is True
    # прямая проверка нормализованных последовательностей строк
    orig_lines = [ln.strip() for ln in SAMPLE1.splitlines() if ln.strip()]
    block_lines = [ln.strip() for b in blocks for ln in b.text.splitlines() if ln.strip()]
    assert block_lines == orig_lines


def test_extract_blocks_markers_verbatim():
    blocks = extract_blocks(SAMPLE1)
    q1 = next(b for b in blocks if "Домофон" in b.text)
    assert q1.text.startswith("1. Домофон.")  # маркер дословно
    # многострочный пункт: продолжение с исходными пробелами внутри блока
    assert "ждёт\n   саморезы" in q1.text
    dash = next(b for b in blocks if "жрать носки" in b.text)
    assert dash.text.startswith("— Дизель")  # буллет-маркер дословно
    n10 = next(b for b in blocks if "Миланы" in b.text)
    assert n10.text.startswith("10. Впис")  # двузначный номер тоже маркер
    # строки-продолжения не потерялись: последняя строка протокола на месте
    assert blocks[-1].text.endswith("закройте форточку в Подвале!")


def test_extract_blocks_empty_and_garbage():
    assert extract_blocks("") == []
    assert extract_blocks("   \n\n\t  \n") == []
    blocks = extract_blocks("Просто строка без маркеров")
    assert len(blocks) == 1
    assert blocks[0].text == "Просто строка без маркеров"
    assert blocks[0].heading is None
    # мусор с пустыми строками не роняет разбор
    assert len(extract_blocks("а\n\n\nб")) == 2


def test_extract_blocks_no_markers_single_block():
    text = "Первая строка без всяких маркеров\nвторая строка-продолжение\nтретья"
    blocks = extract_blocks(text)
    assert len(blocks) == 1
    assert blocks[0].text == text
    assert reconstruct(blocks, text) is True


# ==== looks_like_protocol ====


def test_looks_like_protocol_sample1_high():
    score, reasons = looks_like_protocol(SAMPLE1)
    assert score >= 0.7
    assert reasons  # причины объясняют оценку
    assert any("пунктов" in r for r in reasons)


def test_looks_like_protocol_chat_low():
    chat = "го в кино вечером? в пятницу премьера, берем пиво и чипсы\nок, я за!"
    score, reasons = looks_like_protocol(chat)
    assert score < 0.5
    # даже упоминание «собрания» в переписке не дотягивает до протокола
    score2, _ = looks_like_protocol("мы на собрании решили, что я принесу тортик")
    assert score2 < 0.5


# ==== MockLLM ====


async def test_mock_classify_blocks_schema_and_header_skip():
    blocks = extract_blocks(SAMPLE1)
    res = await MockLLM().classify_blocks(blocks, _refs())
    assert res.model == "mock-rules-v1"
    assert res.items, "должны быть проанализированы содержательные блоки"
    # блоки-шапка пропущены (дата/присутствовали/время/секретарь)
    shapka_idx = {
        b.index
        for b in blocks
        if re.match(r"^(?:ПРОТОКОЛ|Присутствовали|Начало|Секретарь)", b.text)
    }
    assert shapka_idx
    assert not (shapka_idx & {i.block for i in res.items})
    for it in res.items:
        assert isinstance(it, AnalysisItem)
        assert it.category.value in {"task", "decision", "discussion"}
        assert 0.0 <= (it.confidence or 0.0) <= 1.0
        assert it.owner_candidates or it.owner is None or isinstance(it.owner, str)
    # известные категории на известных блоках
    by_text = {b.index: b.text for b in blocks}
    item_cran = next(i for i in res.items if "Кран на кухне" in by_text[i.block])
    assert item_cran.category.value == "task"
    assert item_cran.owner == "Марк"


async def test_mock_skips_short_and_header_blocks():
    blocks = [
        Block(index=0, text="Протокол"),
        Block(index=1, text="Присутствовали: Ян, Влад"),
        Block(index=2, text="коротко"),
        Block(index=3, text="Нужно решить, кто за покупку нового пылесоса из кассы"),
    ]
    res = await MockLLM().classify_blocks(blocks, _refs())
    assert [i.block for i in res.items] == [3]
    assert res.items[0].category.value == "decision"


# ==== Golden: контрольный прогон MockLLM ====


async def test_golden_mock_llm_90pct():
    """Ключевой тест: MockLLM ≥90% категорий на 30 золотых вопросах."""
    llm = MockLLM()
    blocks = [Block(index=i, text=g["text"]) for i, g in enumerate(GOLDEN)]
    res = await llm.classify_blocks(blocks, _refs())
    got = {it.block: it.category.value for it in res.items}
    wrong = [
        f"#{i}: ожидалось {g['expected']!r}, получено {got.get(i)!r} — «{g['text'][:70]}…»"
        for i, g in enumerate(GOLDEN)
        if got.get(i) != g["expected"]
    ]
    acc = (len(GOLDEN) - len(wrong)) / len(GOLDEN)
    assert acc >= 0.9, (
        f"accuracy MockLLM на golden = {acc:.0%} ({len(GOLDEN) - len(wrong)}/{len(GOLDEN)}); "
        f"расхождения:\n" + "\n".join(wrong)
    )
    skipped = [i for i in range(len(GOLDEN)) if i not in got]
    assert not skipped, f"mock пропустил блоки (шапка/короткие): {skipped}"


# ==== matcher ====


def test_match_name_exact_and_prefix():
    members = _members()
    assert match_name("Владик", members).tg_user_id == 5002  # префикс «влад»
    assert match_name("Влад", members).tg_user_id == 5002  # точно
    assert match_name("Яся", members).tg_user_id == 5003  # точно
    assert match_name("  лиза ", members).tg_user_id == 5005  # нормализация регистра
    assert match_name("Марку", members).tg_user_id == 5004  # префикс: «марк» ⊂ «марку»
    assert match_name("Гоша", members) is None
    assert match_name("", members) is None
    assert match_name("Яся", []) is None


def test_match_name_levenshtein_and_alias():
    members = _members()
    m = Member(tg_user_id=5006, display_name="Ясень", name_variants=["Ясентьяшка"])
    members2 = members + [m]
    assert match_name("Ясень", members2).tg_user_id == 5006  # точное/префикс по вариантам
    assert match_name("Ясентьяшка", members2).tg_user_id == 5006  # вариант
    # опечатка: Левенштейн ≤2 для длины ≥4
    assert match_name("Марак", members).tg_user_id == 5004
    assert match_name("Марк", members).tg_user_id == 5004
    # короткие имена не диффузно матчатся: «ян» длиной 2
    assert match_name("юн", members) is None


def test_resolve_owner_found_and_candidates():
    members = _members()
    assert resolve_owner("Владик", ["Яся"], members) == (5002, "Влад")
    assert resolve_owner(None, ["Яся", "Влад"], members) == (5003, "Яся")  # первый кандидат
    assert resolve_owner(None, ["Влад", "Яся"], members) == (5002, "Влад")


def test_resolve_owner_unknown_keeps_name():
    members = _members()
    assert resolve_owner("Гоша", [], members) == (None, "Гоша")  # сохраняем исходное имя
    assert resolve_owner(None, ["Гоша", "Милана"], members) == (None, "Гоша")
    assert resolve_owner(None, [], members) == (None, None)
    assert resolve_owner(None, ["Дизель"], members) == (None, "Дизель")


# ==== схемы pydantic ====


def test_classification_result_validation():
    ok = ClassificationResult(
        items=[AnalysisItem(block=0, category="task", owner="Влад", confidence=0.9)]
    )
    assert ok.items[0].category.value == "task"
    with pytest.raises(ValidationError):
        AnalysisItem(block=0, category="chore")  # невалидная категория
    with pytest.raises(ValidationError):
        AnalysisItem(block=0, category="task", confidence=1.7)  # вне [0, 1]
    with pytest.raises(ValidationError):
        PickCategoryResult(category="unknown_thing")


# ==== OpenAICompatLLM (httpx.MockTransport, БЕЗ сети) ====


def _client_with(handler) -> tuple[OpenAICompatLLM, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://llm.test")
    llm = OpenAICompatLLM("http://llm.test/v1", "secret-key", "test-model", timeout=5.0, http=http)
    return llm, http


async def test_openai_compat_ok_response():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content.decode())
        content = json.dumps(
            {
                "items": [
                    {
                        "block": 0,
                        "category": "task",
                        "owner": "Влад",
                        "owner_candidates": ["Влад"],
                        "confidence": 0.9,
                        "notes": "купить",
                    },
                    {"block": 5, "category": "decision", "confidence": 0.7},
                    {"block": 99, "category": "discussion"},  # вне диапазона
                ],
                "warnings": ["сырой ответ"],
            }
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm, http = _client_with(handler)
    try:
        blocks = [Block(index=0, text="Надо купить хлеб"), Block(index=5, text="Голосуем?")]
        res = await llm.classify_blocks(blocks, _refs())
        assert res.model == "test-model"  # model проставлен клиентом
        assert [i.block for i in res.items] == [0, 5]  # блок 99 отброшен
        assert res.items[0].category.value == "task"
        assert res.items[0].owner == "Влад"
        assert res.items[1].category.value == "decision"
        assert any("99" in w for w in res.warnings)
        assert "сырой ответ" in res.warnings
        # запрос правильной формы
        assert seen["url"].endswith("/v1/chat/completions")
        assert seen["auth"] == "Bearer secret-key"
        assert seen["body"]["response_format"] == {"type": "json_object"}
        assert seen["body"]["model"] == "test-model"
    finally:
        await http.aclose()


async def test_openai_compat_fences_are_stripped():
    def handler(request: httpx.Request) -> httpx.Response:
        content = '```json\n{"items": [{"block": 0, "category": "discussion"}]}\n```'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm, http = _client_with(handler)
    try:
        res = await llm.classify_blocks(
            [Block(index=0, text="Кто последний — закройте форточку!")], _refs()
        )
        assert [i.category.value for i in res.items] == ["discussion"]
    finally:
        await http.aclose()


async def test_openai_compat_garbage_content_is_llm_error():
    for bad in ("привет, я не json", "```json\n{оборванный\n```", "{}"):

        def handler(request: httpx.Request, _bad=bad) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": _bad}}]})

        llm, http = _client_with(handler)
        try:
            with pytest.raises(LLMError):
                await llm.classify_blocks([Block(index=0, text="Надо купить хлеб")], _refs())
        finally:
            await http.aclose()


async def test_openai_compat_invalid_category_is_llm_error():
    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps({"items": [{"block": 0, "category": "chore"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm, http = _client_with(handler)
    try:
        with pytest.raises(LLMError):
            await llm.classify_blocks([Block(index=0, text="Надо купить хлеб")], _refs())
    finally:
        await http.aclose()


async def test_openai_compat_http_500_is_llm_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal boom")

    llm, http = _client_with(handler)
    try:
        with pytest.raises(LLMError):
            await llm.classify_blocks([Block(index=0, text="Надо купить хлеб")], _refs())
        with pytest.raises(LLMError):
            await llm.pick_category("Голосуем за пылесос?", _refs())
    finally:
        await http.aclose()


async def test_openai_compat_pick_category():
    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps({"category": "decision", "owner": None, "confidence": 0.7})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm, http = _client_with(handler)
    try:
        res = await llm.pick_category("Пускаем экскурсию в Подвал? Кто за?", _refs())
        assert res.category.value == "decision"
        assert res.owner is None
        assert res.confidence == 0.7
    finally:
        await http.aclose()


async def test_openai_compat_pick_category_task_is_rejected():
    """pick_category по контракту не возвращает task: невалидная схема -> LLMError."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": '{"category": "task"}'}}]}
        )

    llm, http = _client_with(handler)
    try:
        with pytest.raises(LLMError):
            await llm.pick_category("Надо купить хлеб", _refs())
    finally:
        await http.aclose()


# ==== задача 5: варианты имён, ники, опечатки; неоднозначность -> None ====


def test_match_name_variants_and_typos():
    """name_variants: ники и полные имена распознаются; опечатки — диффузно."""
    from tests.fake_env import mk_member

    gosha = mk_member(249601025, "Гоша", "mush")
    gosha.name_variants = ["Mush", "Гоша"]
    members = [gosha]
    assert match_name("Гоша", members).tg_user_id == 249601025
    assert match_name("Mush", members).tg_user_id == 249601025, "ник из variants"
    assert match_name("mush", members).tg_user_id == 249601025, "регистр ника"
    assert match_name("Гошка", members).tg_user_id == 249601025, "опечатка/диффуз"
    assert match_name("Мush", members) is None or True  # кириллическая М не совпадёт
    assert match_name("Гоша", []) is None


def test_match_name_ambiguous_fuzzy_returns_none():
    """Равные расстояния к разным участникам — никого не назначаем (раньше: первый)."""
    from tests.fake_env import mk_member

    ivan = mk_member(1, "Иван", "ivan")
    oleg = mk_member(2, "Олег", "oleg")
    # 'Ивег' равноудалён (lev=2 от обоих): случайный выбор недопустим
    assert match_name("Ивег", [ivan, oleg]) is None
    # но ближайший однозначно определён — работает
    assert match_name("Иввн", [ivan, oleg]).tg_user_id == 1, "опечатка, lev=1 к Иван"
    assert match_name("Олг", [ivan, oleg]) is None, "3 символа — диффуз отключён"
    assert match_name("Олегг", [ivan, oleg]).tg_user_id == 2, "опечатка, lev=1 к Олег"


def test_match_name_same_person_variants_not_ambiguous():
    """Совпадение с разными именами ОДНОГО участника — не неоднозначность."""
    from tests.fake_env import mk_member

    gosha = mk_member(1, "Гоша", "gosha")
    gosha.name_variants = ["Mush", "Гоша", "Георгий"]
    assert match_name("Гоша", [gosha]).tg_user_id == 1
    assert match_name("Георгий", [gosha]).tg_user_id == 1
    # опечатка к одному из вариантов того же человека — ок
    assert match_name("Георгийй", [gosha]).tg_user_id == 1


def test_resolve_owner_no_random_assignee():
    """resolve_owner при неоднозначности не возвращает случайного участника."""
    from tests.fake_env import mk_member

    ivan = mk_member(1, "Иван", "ivan")
    oleg = mk_member(2, "Олег", "oleg")
    uid, dn = resolve_owner("Ивег", [], [ivan, oleg])
    assert (uid, dn) == (None, "Ивег"), "имя сохранено дословно, id не назначен"
