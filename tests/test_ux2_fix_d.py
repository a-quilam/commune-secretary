"""Пакет D: настоящий Rich Message для итогового протокола.

Проверки: параметр rich_message в sendRichMessage (не верхнеуровневый blocks),
rich-блоки итогового протокола (heading/list/divider/footer) для ЛЮБОЙ длины,
сохранность всех строк исходника, многочастность, strict-режим use_rich="on"
(RichPublishError без молчаливого отката), повторы без дублей.
"""

from __future__ import annotations

import json
import re
from collections import Counter

import httpx
import pytest

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.domain import Category, SessionState, Status
from commune_secretary.llm.mock import MockLLM
from commune_secretary.parser import extract_blocks
from commune_secretary.storage import Repo, connect
from commune_secretary.tg.api import BotApi, TelegramError
from commune_secretary.tg.normalize import parse_update
from commune_secretary.tg.rich_adapter import (
    RichPublishError,
    build_protocol_blocks,
    parse_rich_blocks,
    publish,
    split_protocol_blocks,
)
from tests.fake_env import FakeApi, make_message, make_rich_message, mk_member
from tests.test_e_publish import add_all_questions, long_protocol

CHAT = -1002000
THREAD = 55
TEST_CHAT = -1009999
TEST_THREAD = 77
INITIATOR = 999
TUE_START = msk(2026, 1, 6, 22, 0)
TUE_END = msk(2026, 1, 13, 21, 30)

PROTOCOL = """Протокол собрания 6 января
Присутствовали: Ян, Влад, Яся, Марк, Лиза
Секретарь: Ян

1. Нужно купить хлеб в магазине до пятницы — Ян занимается закупкой продуктов на неделю.
2. Надо починить кран в ванной комнате — Влад делает ремонт сантехники в свободное время.
3. Нужно подготовить квартальный отчёт — Лиза планирует закончить все бумаги к среде.
4. Надо привезти дрова на склад — Марк отвечает за доставку топлива на склад.
5. Нужно повесить полку на кухне — Яся исполнитель, дедлайн по полке в субботу.
"""

NEEDLES = ["хлеб", "кран", "отчёт", "дрова", "полку"]
ASSIGNEES = [(5001, "Ян"), (5002, "Влад"), (5005, "Лиза"), (5004, "Марк"), (5003, "Яся")]


def flat_text(blocks: list[dict]) -> str:
    """Плоский текст rich-блоков: все text-узлы.

    RichText-массивы соединяются БЕЗ разделителя (bold+plain = строка целиком),
    блоки — с "\n" (каждая исходная строка остаётся отдельной строкой).
    """

    def node_text(obj) -> str:
        if isinstance(obj, str):
            return obj
        if isinstance(obj, list):
            return "".join(node_text(x) for x in obj)
        if isinstance(obj, dict):
            parts: list[str] = []
            t = obj.get("text")
            if t is not None:
                parts.append(node_text(t))
            for key in ("blocks", "items"):
                for sub in obj.get(key) or []:
                    parts.append(node_text(sub))
            return "\n".join(p for p in parts if p != "") if parts else ""
        return ""

    return "\n".join(node_text(b) for b in blocks)


def rich_calls(api: FakeApi, chat_id: int | None = None) -> list:
    return [
        c
        for c in api.calls
        if c.method == "sendRichMessage"
        and (chat_id is None or c.payload.get("chat_id") == chat_id)
    ]


def make_rapp(tmp_path, now, api: FakeApi | None = None, **extra):
    """App с use_rich="on" (главный режим пакета D)."""
    clock = FakeClock(now)
    api = api or FakeApi()
    base = dict(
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
        use_rich="on",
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


async def seed_full(tmp_path, protocol_text: str = PROTOCOL, api: FakeApi | None = None, **extra):
    """Полная сессия COLLECTING с протоколом и вопросами (как test_e seed)."""
    app, repo, clock, api = make_rapp(tmp_path, TUE_START, api=api, **extra)
    for uid, name in [(5001, "Ян"), (5002, "Влад"), (5003, "Яся"), (5004, "Марк"), (5005, "Лиза")]:
        repo.upsert_member(mk_member(uid, name), clock.now())
    bounds_since = TUE_START
    sid = repo.create_session(bounds_since, TUE_END, SessionState.COLLECTING, clock.now()).id
    upd = make_message(protocol_text, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=101)
    await app.handle_update(upd)
    blocks = extract_blocks(protocol_text)
    return app, repo, clock, api, sid, blocks


def add_question(
    repo,
    sid,
    blocks,
    needle,
    *,
    at,
    status=Status.NO_ANSWER,
    assignee_id=None,
    assignee_name=None,
    category=Category.TASK,
    **extra,
) -> int:
    b = next(b for b in blocks if needle in b.text)
    return repo.insert_question(
        sid,
        b.index - 2,
        source_anchor=f"block:{b.index}",
        source_text=b.text,
        category=category,
        assignee_id=assignee_id,
        assignee_name=assignee_name,
        at=at,
        status=status,
        **extra,
    )


async def close_at_deadline(app: App, clock: FakeClock) -> None:
    clock.set(TUE_END)
    await app.handle_scheduled(clock.now())


def final_flat_text(api: FakeApi) -> str:
    """Плоский текст rich-публикации (все sendRichMessage в целевой чат)."""
    chunks = [flat_text(c.payload["rich_message"]["blocks"]) for c in rich_calls(api, CHAT)]
    return "\n".join(chunks)


# ==== D01: параметр rich_message (не верхнеуровневый blocks) ====


async def test_d01_api_sends_rich_message_param():
    """D01: BotApi шлёт {"chat_id", "rich_message": {...}} без верхнеуровневого blocks."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        api = BotApi("TESTTOKEN", http=client)
        blocks = [{"type": "paragraph", "text": "Привет"}]
        res = await api.send_rich_message(CHAT, {"blocks": blocks}, message_thread_id=THREAD)
        assert res["message_id"] == 42
    finally:
        await client.aclose()
    body = captured["body"]
    assert "sendRichMessage" in captured["url"]
    assert body["chat_id"] == CHAT
    assert body["message_thread_id"] == THREAD
    assert "rich_message" in body, "параметр называется rich_message"
    assert body["rich_message"] == {"blocks": blocks}
    assert "blocks" not in body, "верхнеуровневый blocks — ошибка API"


# ==== D02: 8-КБ протокол с use_rich="on" ====


async def test_d02_long_protocol_rich_plus_archive(tmp_path):
    """D02: длинная СВОДКА (is_long) с use_rich="on": sendRichMessage с полной
    сводкой + архивный TXT сводки и дословный исходник отдельными файлами;
    caption-подмены нет."""
    protocol = long_protocol(n=40)
    assert len(protocol) > 4096, "8-КБ протокол"
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_all_questions(repo, sid, blocks, at=clock.now())
    await close_at_deadline(app, clock)
    rich = rich_calls(api, CHAT)
    assert rich, "итоговый протокол ушел sendRichMessage"
    docs = api.messages(CHAT, "sendDocument")
    assert docs, "архивные файлы приложены (is_long)"
    summary_docs = [d for d in docs if "protocol_source_" not in d.payload["filename"]]
    source_docs = [d for d in docs if "protocol_source_" in d.payload["filename"]]
    assert summary_docs, "архивный TXT сводки приложен"
    assert source_docs, "дословный исходник приложен отдельным файлом"
    assert summary_docs[0].payload["filename"].startswith("protocol_")
    # ПОЛНЫЙ текст сводки в rich-сообщениях (не caption-подмена)
    flat = final_flat_text(api)
    for i in range(1, 41):
        assert f"материал номер {i}" in flat, f"пункт {i} потерян"
    assert "📋 Актуализированный протокол" in flat
    assert "ЗАДАЧИ" in flat
    # sendMessage текстом публикации нет (не подмена)
    msgs = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Актуализированный протокол" in (c.payload.get("text") or "")
    ]
    assert not msgs, "молчаливой подмены rich->sendMessage нет"


async def test_d02b_short_protocol_single_rich_no_document(tmp_path):
    """D02-вариант: короткая сводка use_rich="on" -> ОДИН sendRichMessage;
    документом уходит только дословный исходник, sendMessage публикации НЕТ."""
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path)
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.IN_PROGRESS,
    )
    await close_at_deadline(app, clock)
    rich = rich_calls(api, CHAT)
    assert len(rich) == 1, "одна rich-часть для короткой сводки"
    docs = api.messages(CHAT, "sendDocument")
    assert all("protocol_source_" in d.payload["filename"] for d in docs), (
        "документом идёт только исходник"
    )
    msgs = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Актуализированный протокол" in (c.payload.get("text") or "")
    ]
    assert msgs == []
    assert "📋 Актуализированный протокол" in flat_text(rich[0].payload["rich_message"]["blocks"])


# ==== D03: входящий rich_message разбирается без потерь ====


async def test_d03_incoming_rich_parse_roundtrip():
    """D03: make_rich_message -> parse_update -> parse_rich_blocks: тексты блоков."""
    src = ["Шапка протокола", "1. Вопрос один", "2. Вопрос два"]
    upd = make_rich_message(src, message_id=110)
    kind, msg = parse_update(upd)
    assert kind == "message"
    blocks = parse_rich_blocks(msg)
    assert [b.text for b in blocks] == src
    assert [b.kind for b in blocks] == ["paragraph", "paragraph", "paragraph"]


# ==== D04: строки/URL сохраняются в rich-публикации ====


async def test_d04_lines_and_url_preserved(tmp_path):
    """D04: строки СВОДКИ присутствуют в rich-публикации ровно один раз;
    строки исходного протокола дословно сохраняются в файле-исходнике, URL не изменён."""
    protocol = (
        PROTOCOL + "\n6. Нужно прочитать регламент по ссылке https://example.com/дом до среды.\n"
    )
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    qid = add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    repo.update_question(qid, status=Status.DONE, answered_at=clock.now())
    add_question(
        repo, sid, blocks, "регламент", at=clock.now(), assignee_id=5002, assignee_name="Влад"
    )
    await close_at_deadline(app, clock)
    # rich-текст совпадает со СВОДКОЙ renderer построчно (мультимножество строк)
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    doc = "\n".join(
        o["payload"]["text"] for o in sorted(rows, key=lambda o: o["payload"].get("part_no", 0))
    )
    rich_doc = final_flat_text(api)
    doc_counter = Counter(ln.strip() for ln in doc.splitlines() if ln.strip())
    rich_counter = Counter(ln.strip() for ln in rich_doc.splitlines() if ln.strip())
    assert not (doc_counter - rich_counter), f"потеряны строки сводки: {dict(doc_counter - rich_counter)}"
    assert not (rich_counter - doc_counter), f"лишние строки в rich: {dict(rich_counter - doc_counter)}"
    # дословный исходник (файл) сохраняет ВСЕ строки протокола, включая URL
    source_docs = [d for d in api.messages(CHAT, "sendDocument") if "protocol_source_" in d.payload["filename"]]
    assert source_docs, "исходник идёт отдельным файлом"
    src = source_docs[0].payload["document"].decode("utf-8")
    num_mark = re.compile(r"^\s*\d{1,3}[.)]\s+")
    src_stripped = {num_mark.sub("", ln.strip()) for ln in protocol.splitlines() if ln.strip()}
    out_stripped = {num_mark.sub("", ln.strip()) for ln in src.splitlines() if ln.strip()}
    lost = {ln for ln in src_stripped if ln not in out_stripped}
    assert not lost, f"строки протокола потеряны в исходнике: {lost}"
    assert "https://example.com/дом" in src, "URL не изменён"
    assert "https://example.com/%D0" not in src, "URL не percent-encoded"


# ==== D05: структура блоков по трём категориям ====


async def test_d05_section_headings_and_list_values(tmp_path):
    """D05: ЗАДАЧИ / ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ / ОБСУЖДЕНИЯ -> heading-блоки,
    пункты — list с обязательным label и номером в value."""
    from commune_secretary.domain import Category

    protocol = PROTOCOL + (
        "\n6. Стоит обсудить расписание дежурств — кто когда может подменять.\n"
        "7. Решили собрание переносить на 20:00 — теперь оно начинается раньше.\n"
    )
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
    for needle, (uid, name) in list(zip(NEEDLES[1:], ASSIGNEES[1:], strict=False)):
        add_question(repo, sid, blocks, needle, at=clock.now(), assignee_id=uid, assignee_name=name)
    add_question(
        repo,
        sid,
        blocks,
        "расписание дежурств",
        at=clock.now(),
        assignee_id=5003,
        assignee_name="Яся",
        category=Category.DISCUSSION,
    )
    q_disc = repo.list_questions(sid)[-1]
    repo.update_question(q_disc["id"] if isinstance(q_disc, dict) else q_disc.id, not_task=1)
    add_question(
        repo,
        sid,
        blocks,
        "переносить на 20:00",
        at=clock.now(),
        assignee_id=5004,
        assignee_name="Марк",
        category=Category.DECISION,
    )
    q_dec = repo.list_questions(sid)[-1]
    repo.update_question(
        q_dec["id"] if isinstance(q_dec, dict) else q_dec.id,
        not_task=1,
        status=Status.NEEDS_DECISION,
    )
    await close_at_deadline(app, clock)
    all_blocks: list[dict] = []
    for c in rich_calls(api, CHAT):
        all_blocks.extend(c.payload["rich_message"]["blocks"])
    headings = [b for b in all_blocks if b.get("type") == "heading"]
    heading_texts = [b.get("text") for b in headings]
    assert "ЗАДАЧИ" in heading_texts
    assert "ОБСУЖДЕНИЯ" in heading_texts
    assert "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ" in heading_texts
    lists = [b for b in all_blocks if b.get("type") == "list"]
    assert lists, "пункты оформлены списками"
    values = [it.get("value") for b in lists for it in b.get("items", [])]
    assert 1 in values and 2 in values, "value = номер пункта"
    labels = [it.get("label") for b in lists for it in b.get("items", [])]
    assert labels and all(lb for lb in labels), "label обязателен в list item"


# ==== D06: статусная строка в том же list-item, что и пункт ====


async def test_d06_status_line_inside_list_item(tmp_path):
    """D06: «Статус: ✅ Сделано» — в blocks ТОГО ЖЕ item, что и пункт."""
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path)
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
    add_question(
        repo, sid, blocks, NEEDLES[1], at=clock.now(), assignee_id=5002, assignee_name="Влад"
    )
    await close_at_deadline(app, clock)
    all_blocks: list[dict] = []
    for c in rich_calls(api, CHAT):
        all_blocks.extend(c.payload["rich_message"]["blocks"])
    lists = [b for b in all_blocks if b.get("type") == "list"]
    item_texts = [
        "\n".join(flat_text(it.get("blocks", [])).splitlines()) for b in lists for it in b["items"]
    ]
    task_item = next(t for t in item_texts if NEEDLES[0] in t)
    assert "Статус: ✅ Сделано" in task_item, "статусная строка в том же элементе списка"
    assert "Ответственный: Ян" in task_item, "ответственный в том же элементе списка"
    other_item = next(t for t in item_texts if NEEDLES[1] in t)
    assert "⚪ Нет ответа" in other_item
    # ярлыки статусных строк выделены bold; конкатенация частей = строка целиком
    labels = {"Ответственный:", "Статус:", "Ответ:"}
    seen_labels: set[str] = set()
    for b in lists:
        for it in b["items"]:
            for pb in it["blocks"]:
                if isinstance(pb.get("text"), list):
                    joined = "".join(t if isinstance(t, str) else t.get("text", "") for t in pb["text"])
                    first = pb["text"][0]
                    assert isinstance(first, dict) and first["type"] == "bold", "первый узел — bold"
                    assert first["text"] in labels, first["text"]
                    # plain-остаток строки — СТРОКА, а не узел {"type":"plain"}
                    assert all(isinstance(t, str) or t.get("type") != "plain" for t in pb["text"][1:])
                    seen_labels.add(first["text"])
                    assert joined.startswith(first["text"])
    assert seen_labels == labels, "все три ярлыка блока вопроса размечаются"


# ==== D07: многострочные пункты не теряются ====


async def test_d07_multiline_item_preserved(tmp_path):
    """D07: многострочный пункт сохранён дословно в файле-исходнике;
    в сводке — короткий заголовок."""
    protocol = PROTOCOL + (
        "\n6. Нужно провести большую уборку в зале и на кухне\n"
        "перед приходом гостей в субботу,\n"
        "расписать дежурства по дням недели.\n"
    )
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(repo, sid, blocks, "уборку", at=clock.now(), assignee_id=5003, assignee_name="Яся")
    await close_at_deadline(app, clock)
    source_docs = [
        d for d in api.messages(CHAT, "sendDocument") if "protocol_source_" in d.payload["filename"]
    ]
    assert source_docs, "исходник отдельным файлом"
    src = source_docs[0].payload["document"].decode("utf-8")
    for frag in (
        "Нужно провести большую уборку в зале и на кухне",
        "перед приходом гостей в субботу,",
        "расписать дежурства по дням недели.",
    ):
        assert frag in src, f"строка потеряна: {frag!r}"
    # в сводке вопрос есть (короткий заголовок по первой строке пункта)
    assert "Нужно провести большую уборку в зале и на кухне" in final_flat_text(api)


# ==== D08: инвариант build_protocol_blocks ====


def test_d08_build_protocol_blocks_lines_exactly_once():
    """D08: конкатенация text-полей блоков содержит каждую непустую строку ровно раз."""
    text = (
        "📋 Актуализированный протокол\n"
        "Собрание: 06.01.2026\n"
        "\n"
        "ЗАДАЧИ\n"
        "\n"
        "1. Купить хлеб до пятницы.\n"
        "Ответственный: Ян\n"
        "Статус: ✅ Сделано\n"
        "Ответ: взял деньги у Веры\n"
        "2. Починить кран.\n"
        "Ответственный: Влад\n"
        "Статус: ⚪ Нет ответа\n"
        "Ответ: — Опрос не доставлялся\n"
        "\n"
        "ОБСУЖДЕНИЯ\n"
        "\n"
        "1. Расписание дежурств.\n"
        "\n"
        "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ\n"
        "\n"
        "1. Собрание переносится на 20:00.\n"
        "\n"
        "КТО НЕ ОТВЕТИЛ\n"
        "\n"
        "Получили опрос и не ответили: Влад\n"
    )
    blocks = build_protocol_blocks(text)
    # структура
    assert blocks[0] == {
        "type": "heading",
        "text": "📋 Актуализированный протокол",
        "size": 2,
    }
    types = [b["type"] for b in blocks]
    assert "list" in types and "heading" in types
    for b in blocks:
        if b["type"] == "heading":
            assert 1 <= b["size"] <= 6
        if b["type"] == "list":
            for it in b["items"]:
                assert it.get("label"), "label обязателен в list item"
    # строки ровно один раз
    flat = flat_text(blocks)
    src_counter = Counter(ln.strip() for ln in text.splitlines() if ln.strip())
    doc_counter = Counter(ln.strip() for ln in flat.splitlines() if ln.strip())
    assert doc_counter == src_counter, (
        f"+{dict(doc_counter - src_counter)} -{dict(src_counter - doc_counter)}"
    )
    # заголовки разделов — ровно по одному heading
    heads = [b.get("text") for b in blocks if b["type"] == "heading"]
    for title in ("ЗАДАЧИ", "ОБСУЖДЕНИЯ", "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", "КТО НЕ ОТВЕТИЛ"):
        assert heads.count(title) == 1, title


def test_d08b_inner_title_like_line_is_paragraph():
    """Строка «ЗАДАЧИ» внутри многострочного пункта — paragraph, не heading."""
    text = (
        "📋 Актуализированный протокол\n"
        "\n"
        "ЗАДАЧИ\n"
        "\n"
        "1. Пункт про важное:\n"
        "ЗАДАЧИ: так начинается продолжение\n"
        "Ответственный: не определён\n"
        "Статус: ⚪ Нет ответа\n"
        "Ответ: — Опрос не доставлялся\n"
    )
    blocks = build_protocol_blocks(text)
    flat = flat_text(blocks)
    src_counter = Counter(ln.strip() for ln in text.splitlines() if ln.strip())
    doc_counter = Counter(ln.strip() for ln in flat.splitlines() if ln.strip())
    assert doc_counter == src_counter
    heads = [b.get("text") for b in blocks if b["type"] == "heading"]
    assert heads.count("ЗАДАЧИ") == 1, "второе вхождение — не заголовок (внутри пункта)"


# ==== D09: многочастность > 32768 символов ====


def test_d09_split_never_breaks_list_item():
    """split: list-группа не рвётся; пустых частей нет."""
    blocks: list[dict] = []
    for i in range(1, 61):
        blocks.append(
            {
                "type": "list",
                "items": [
                    {
                        "blocks": [{"type": "paragraph", "text": f"{i}. Пункт {i} " + "х" * 900}],
                        "value": i,
                    }
                ],
            }
        )
    parts = split_protocol_blocks(blocks, limit_blocks=400, limit_chars=30000)
    assert len(parts) >= 2
    assert all(parts), "пустых частей нет"
    seen: list[str] = []
    for part in parts:
        chars = len(flat_text(part))
        assert chars <= 30000, f"часть длиннее лимита: {chars}"
        seen.extend(t for t in flat_text(part).splitlines() if t.strip())
    nums = sorted(int(s.split(".")[0]) for s in seen)
    assert nums == list(range(1, 61)), "все элементы списков на месте ровно по разу"
    for i in range(1, 61):
        assert sum(f"Пункт {i} " in t for t in seen) == 1, f"пункт {i} ровно один раз"


async def test_d09b_huge_protocol_multichat_parts(tmp_path):
    """D09: протокол > 32768 символов: >=2 sendRichMessage, конкатенация частей
    содержит все строки ровно один раз, каждая часть < 32768."""
    protocol = long_protocol(n=230)
    assert len(protocol) > 32768
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_all_questions(repo, sid, blocks, at=clock.now())
    await close_at_deadline(app, clock)
    parts = rich_calls(api, CHAT)
    assert len(parts) >= 2, "сводка поделена на несколько sendRichMessage"
    flat = final_flat_text(api)
    # сверка rich-текста со СВОДКОЙ (payload частей; нумерация страниц входит в оба)
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    doc = "\n".join(
        o["payload"]["text"] for o in sorted(rows, key=lambda o: o["payload"].get("part_no", 0))
    )
    src_counter = Counter(ln.strip() for ln in doc.splitlines() if ln.strip())
    doc_counter = Counter(ln.strip() for ln in flat.splitlines() if ln.strip())
    assert not (src_counter - doc_counter), f"потеряны строки сводки: {list(src_counter - doc_counter)[:5]}"
    assert not (doc_counter - src_counter), f"лишние строки в rich: {list(doc_counter - src_counter)[:5]}"
    # нумерация частей видна читателю
    assert "Сводка — часть 1 из" in flat
    for c in parts:
        flat_part = flat_text(c.payload["rich_message"]["blocks"])
        assert len(flat_part) < 32768, "часть помещается в лимит rich message"


# ==== D10: повторная публикация без дублей ====


async def test_d10_repeat_finish_no_duplicate_rich(tmp_path):
    """D10: /test_finish дважды: число sendRichMessage не растёт."""
    app, repo, clock, api = make_rapp(tmp_path, msk(2026, 1, 13, 12, 0, 5))

    repo.upsert_member(mk_member(5001, "Влад", "vlad"), clock.now())
    from tests.test_f_scenarios import PROTOCOL as F_PROTOCOL

    upd = make_message(
        F_PROTOCOL, user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=300
    )
    await app.handle_update(upd)

    async def send_cmd(text, mid):
        u = make_message(text, user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=mid)
        await app.handle_update(u)

    await send_cmd("/test_start", 901)
    await app.drain()
    await send_cmd("/test_finish", 902)
    n_first = len(rich_calls(api, TEST_CHAT))
    assert n_first >= 1, "rich-публикация выполнена"
    await send_cmd("/test_finish", 903)
    clock.advance(minutes=10)
    await app.handle_scheduled(clock.now())
    assert len(rich_calls(api, TEST_CHAT)) == n_first, "повтор не создаёт rich-дублей"


# ==== D11: сбой второй части, повтор доставляет только её ====


class PartFailApi(FakeApi):
    """sendRichMessage падает на части fail_part (1-based) и на время блокирует
    обычный путь (иначе откат доставит часть и она не останется pending)."""

    def __init__(self, fail_part: int):
        super().__init__()
        self.fail_part = fail_part
        self.rich_attempts = 0
        self.block_plain = 0

    async def send_rich_message(self, chat_id, rich_message, message_thread_id=None, **extra):
        self.rich_attempts += 1
        if self.rich_attempts == self.fail_part:
            self.block_plain = 1
            raise TelegramError(500, "part boom")
        return await super().send_rich_message(chat_id, rich_message, message_thread_id, **extra)

    async def send_message(self, *args, **kwargs):
        if self.block_plain > 0:
            self.block_plain -= 1
            raise TelegramError(500, "plain boom")
        return await super().send_message(*args, **kwargs)


async def test_d11_partial_failure_retry_only_missing_part(tmp_path):
    """D11: богатый путь и откат падают у 2-й части -> она pending; повтор НЕ
    дублирует 1-ю часть (каждая outbox-часть = один sendRichMessage)."""
    protocol = long_protocol(n=230)  # несколько частей
    app, repo, clock, api, sid, blocks = await seed_full(
        tmp_path, protocol, api=PartFailApi(fail_part=2)
    )
    add_all_questions(repo, sid, blocks, at=clock.now())
    # только закрытие, без следующего _flush_outbox (он в том же тике
    # доставил бы упавшую часть: проверяем именно «сбой остаётся pending»)
    clock.set(TUE_END)
    await app.flow._close_and_publish(repo.get_session(sid), clock.now())
    part_rows = [o for o in repo.outbox_by_session(sid) if o["kind"] == "final_protocol_part"]
    assert len(part_rows) >= 2, "длинная сводка: несколько outbox-частей"
    sent = [o for o in part_rows if o["status"] == "sent"]
    pending = [o for o in part_rows if o["status"] == "pending"]
    assert sent and len(pending) == 1, "все части, кроме упавшей, доставлены; упавшая — pending"
    first_text = sent[0]["payload"]["text"]
    # повтор: сбоя больше нет
    api.rich_attempts = 0
    api.fail_part = 999
    api.block_plain = 0
    clock.advance(minutes=5)
    await app.handle_scheduled(clock.now())
    part_rows = [o for o in repo.outbox_by_session(sid) if o["kind"] == "final_protocol_part"]
    assert all(o["status"] == "sent" for o in part_rows), "все части доставлены"
    flat_successes = [flat_text(c.payload["rich_message"]["blocks"]) for c in rich_calls(api, CHAT)]
    assert flat_successes.count(first_text) == 1, "первая часть НЕ отправлена повторно"
    second = next(o for o in part_rows if o["payload"].get("part_no") == sent[0]["payload"]["part_no"] + 1)
    assert any(second["payload"]["text"] in t for t in flat_successes), "вторая часть доставлена"


# ==== D12: use_rich="on" + сбой -> RichPublishError, без подмены ====


class AllFailApi(FakeApi):
    """sendRichMessage падает ВСЕГДА, пока not disabled (fail() в FakeApi одноразовый,
    а тик делает enqueue+deliver+flush: нужен устойчивый сбой)."""

    def __init__(self):
        super().__init__()
        self.rich_fails = True

    async def send_rich_message(self, chat_id, rich_message, message_thread_id=None, **extra):
        if self.rich_fails:
            raise TelegramError(404, "Not Found: method not found")
        return await super().send_rich_message(chat_id, rich_message, message_thread_id, **extra)


async def test_d12_strict_mode_no_silent_fallback(tmp_path):
    """D12: sendRichMessage недоступен (404) в режиме use_rich="on":
    publish кидает RichPublishError (без молчаливой подмены), НО delivery-слой
    НЕ теряет документ — откат на обычный путь журналируется в payload.error,
    запись становится sent (иначе живой дефект 16.11.2026: часть 1/3 -> failed)."""
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, api=AllFailApi())
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
    await close_at_deadline(app, clock)
    rows = [o for o in repo.outbox_by_session(sid) if o["kind"] == "final_protocol"]
    assert len(rows) == 1
    assert rows[0]["status"] == "sent", "документ доставлен откатом, не потерян"
    assert "rich" in (rows[0]["last_error"] or ""), "откат журналируется (не молчаливый)"
    assert api.messages(CHAT, "sendRichMessage") == [], "rich не ушёл"
    msgs = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Актуализированный протокол" in (c.payload.get("text") or "")
    ]
    assert len(msgs) == 1, "сводка доставлена обычным сообщением (fallback)"
    assert repo.last_log(20) is not None
    assert any(e["kind"] == "publish_rich_unavailable" for e in repo.last_log(20))
    # исходник доставляется отдельным файлом и при ОТКАТЕ rich->plain: иначе
    # дословный недельный корпус молча теряется вместе со сбоем rich-пути
    src_docs = [
        d for d in api.messages(CHAT, "sendDocument") if "protocol_source_" in d.payload["filename"]
    ]
    assert len(src_docs) == 1, "исходник приложен файлом даже при откате rich"
    assert src_docs[0].payload["message_thread_id"] == THREAD
    # напрямую: publish с включённым сбоем кидает RichPublishError (strict on)
    api.rich_fails = True
    with pytest.raises(RichPublishError):
        await publish(
            api,
            CHAT,
            THREAD,
            "📋 Актуализированный протокол\nЗАДАЧИ\n1. X",
            None,
            "on",
            is_final_protocol=True,
        )


async def test_d12b_strict_mode_unit_publish_raises():
    """use_rich="on": неудача sendRichMessage -> RichPublishError (unit)."""
    api = FakeApi()
    api.fail("sendRichMessage", TelegramError(500, "boom"))
    with pytest.raises(RichPublishError):
        await publish(api, CHAT, THREAD, "Заголовок\nТекст", None, "on")


async def test_d12c_auto_mode_falls_back():
    """use_rich="auto": неудача sendRichMessage -> откат с note (не исключение)."""
    api = FakeApi()
    api.fail("sendRichMessage", TelegramError(500, "boom"))
    res = await publish(api, CHAT, THREAD, "Заголовок\nТекст", None, "auto")
    assert res.sent_method == "sendMessage"
    assert res.fell_back is True


# ==== D13: message_thread_id в каждой части ====


async def test_d13_thread_id_on_every_part(tmp_path):
    """D13: payload каждого sendRichMessage содержит message_thread_id == THREAD."""
    protocol = long_protocol(n=230)
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_all_questions(repo, sid, blocks, at=clock.now())
    await close_at_deadline(app, clock)
    parts = rich_calls(api, CHAT)
    assert len(parts) >= 2
    for c in parts:
        assert c.payload.get("message_thread_id") == THREAD
    docs = api.messages(CHAT, "sendDocument")
    assert docs, "файлы (архив сводки + исходник) приложены"
    for c in docs:
        assert c.payload.get("message_thread_id") == THREAD


# ==== D14: scheduler доставляет final_protocol_part (дефект интеграции) ====


async def test_d14_close_publishes_multipart_immediately(tmp_path):
    """D14: обычное закрытие: части финального протокола отправлены СРАЗУ при
    дедлайне (циклом _close_and_publish), published_at установлен."""
    protocol = long_protocol(n=230)
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_all_questions(repo, sid, blocks, at=clock.now())
    # только первый тик с дедлайном: без последующего _flush_outbox-тика
    clock.set(TUE_END)
    await app.handle_scheduled(clock.now())
    parts = rich_calls(api, CHAT)
    assert len(parts) >= 2, "части доставлены немедленно при закрытии"
    sess = repo.get_session(sid)
    assert sess.published_at is not None, "published_at установлен при доставке частей"
    ob = [o for o in repo.outbox_by_session(sid) if o["kind"] == "final_protocol_part"]
    assert all(o["status"] == "sent" for o in ob)


async def test_d14_test_finish_multipart_to_test_topic(tmp_path):
    """D14: /test_finish с длинной сводкой: части уходят в ТЕСТОВЫЙ топик
    сразу (не pending), в основной чат не утекают."""
    app, repo, clock, api = make_rapp(tmp_path, msk(2026, 1, 13, 12, 0, 5))
    for uid, name in [(5001, "Влад"), (5002, "Ян"), (5003, "Яся")]:
        repo.upsert_member(mk_member(uid, name), clock.now())
    upd = make_message(
        long_protocol(n=230),
        user_id=INITIATOR,
        chat_id=TEST_CHAT,
        thread_id=TEST_THREAD,
        message_id=300,
    )
    await app.handle_update(upd)
    await app.handle_update(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await app.drain()
    await app.handle_update(
        make_message(
            "/test_finish", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=902
        )
    )
    parts_test = rich_calls(api, TEST_CHAT)
    assert len(parts_test) >= 2, "rich-части доставлены в тестовый топик при /test_finish"
    assert not rich_calls(api, CHAT), "в основной чат ничего не ушло"
    sid = repo.test_session()
    assert sid is None, "тестовая сессия закрыта"
    ob = [
        o
        for o in repo.outbox_by_session(
            int(
                [e for e in repo.last_log(30) if e["kind"] == "test_closed"][0]["detail"]
                .split("session=")[1]
                .split()[0]
            )
        )
        if o["kind"] == "final_protocol_part"
    ]
    assert ob and all(o["status"] == "sent" for o in ob), "все части sent, без утечки повтора"
