"""Пакет C: настоящий Rich Message итоговой СВОДКИ — визуальная структура.

Формат v3 (живой дефект 16.11.2026): сводка — самостоятельный отчёт,
дословный исходник — отдельным файлом-приложением.

C1  заголовок сводки — heading size 2; шапка (собрание/актуализация/статусы)
    — paragraph'ы с bold-ярлыками;
C2  разделы (ЗАДАЧИ / ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ / ОБСУЖДЕНИЯ) — heading size 4;
C3  пункты — list с обязательным label и value = номер; строки «Ответственный:»,
    «Статус:», «Ответ:» — в том же item (bold-ярлык + plain-остаток);
C4  короткая сводка: ровно один sendRichMessage + файл исходника;
C5  строки сводки — ровно один раз; URL исходника не искажён (в приложении);
C6  длинная сводка: несколько частей; каждая <= 30000 симв.; ни одна часть не
    заканчивается heading'ом (нет «висячих» заголовков);
C7  перенос заголовка на границе частей: heading в начале следующей части;
C9  инвариант flat_text_of: конкатенация rich-текста == текст сводки построчно.
"""

from __future__ import annotations

from collections import Counter

from commune_secretary.domain import Category, Status
from commune_secretary.renderer import preserve_check
from commune_secretary.tg.rich_adapter import (
    build_protocol_blocks,
    flat_text_of,
    split_protocol_blocks,
)
from tests.test_e_publish import add_all_questions, long_protocol
from tests.test_ux2_fix_d import (
    ASSIGNEES,
    CHAT,
    NEEDLES,
    PROTOCOL,
    add_question,
    close_at_deadline,
    flat_text,
    rich_calls,
    seed_full,
)

# ==== C1/C2: структура — заголовки и разделы ====


async def test_c01_header_and_section_headings(tmp_path):
    """Заголовок сводки — heading size 2; разделы ЗАДАЧИ / ПОВЕСТКА И ОБЩИЕ
    РЕШЕНИЯ / ОБСУЖДЕНИЯ — heading size 4; шапка — не заголовок."""
    protocol = PROTOCOL + (
        "\n6. Стоит обсудить расписание дежурств — кто когда подменяет.\n"
        "7. Решили собрание переносить на 20:00 — теперь раньше.\n"
    )
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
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
    await close_at_deadline(app, clock)
    all_blocks: list[dict] = []
    for c in rich_calls(api, CHAT):
        all_blocks.extend(c.payload["rich_message"]["blocks"])
    heads = [b for b in all_blocks if b.get("type") == "heading"]
    by_text = {b["text"]: b["size"] for b in heads}
    assert by_text.get("ЗАДАЧИ") == 4
    assert by_text.get("ОБСУЖДЕНИЯ") == 4
    assert by_text.get("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ") == 4
    doc_head = next(b for b in heads if "Актуализированный протокол" in b["text"])
    assert doc_head["size"] == 2
    # шапка сводки — paragraph'ы, не headings
    assert not any(
        b.get("type") == "heading" and "Собрание:" in (b.get("text") or "") for b in all_blocks
    )
    # шапка содержит даты и число вопросов
    paras = [flat_text([b]) for b in all_blocks if b.get("type") == "paragraph"]
    assert any("Собрание: 06.01.2026" in p for p in paras)
    assert any("Актуализация:" in p and "(МСК)" in p for p in paras)
    assert any(p.startswith("Вопросов:") for p in paras)


# ==== C3: списки, статусы, точечный bold ====


async def test_c02_numbered_items_with_status_in_item(tmp_path):
    """Пункты-задачи — list items с label и value; строки ответственного/статуса/
    ответа — в том же item; ярлык — bold, остаток — plain-строка."""
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path)
    qid = add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
    repo.update_question(qid, comment="взял деньги у Веры")
    add_question(
        repo, sid, blocks, NEEDLES[1], at=clock.now(), assignee_id=5002, assignee_name="Влад"
    )
    await close_at_deadline(app, clock)
    all_blocks: list[dict] = []
    for c in rich_calls(api, CHAT):
        all_blocks.extend(c.payload["rich_message"]["blocks"])
    lists = [b for b in all_blocks if b.get("type") == "list"]
    assert lists
    items = [it for b in lists for it in b["items"]]
    vals = [it.get("value") for it in items]
    assert vals == [1, 2], "value = перенумерованные номера вопросов в сводке"
    assert all(it.get("label") for it in items), "label обязателен в list item"
    done_item = next(it for it in items if NEEDLES[0] in flat_text(it["blocks"]))
    item_flat = flat_text(done_item["blocks"])
    assert "Ответственный: Ян" in item_flat
    assert "Статус: ✅ Сделано" in item_flat
    assert "Ответ: взял деньги у Веры" in item_flat
    # bold только на ярлыке: каждый RichText-параграф = [bold, plain-строка]
    rich_paras = [pb for pb in done_item["blocks"] if isinstance(pb.get("text"), list)]
    assert rich_paras, "строки блока размечены RichText"
    for pb in rich_paras:
        nodes = pb["text"]
        assert isinstance(nodes[0], dict) and nodes[0]["type"] == "bold"
        assert len(nodes) >= 2, "не всё bold: есть plain-остаток"
        # plain-остаток — СТРОКА, а не узел {"type":"plain"} (иначе 400 от Telegram)
        assert all(isinstance(n, str) for n in nodes[1:])


# ==== C4/C5: сохранность строк и URL ====


async def test_c04_lines_and_url_exactly_once(tmp_path):
    """Строки сводки есть в rich-тексте ровно один раз; URL исходника сохранён
    дословно в файле-приложении."""
    protocol = PROTOCOL + "\n6. Нужно прочитать регламент по ссылке https://example.com/дом до среды.\n"
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    await close_at_deadline(app, clock)
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    doc = "\n".join(
        o["payload"]["text"] for o in sorted(rows, key=lambda o: o["payload"].get("part_no", 0))
    )
    rich_doc = "\n".join(flat_text(c.payload["rich_message"]["blocks"]) for c in rich_calls(api, CHAT))
    doc_counter = Counter(ln.strip() for ln in doc.splitlines() if ln.strip())
    rich_counter = Counter(ln.strip() for ln in rich_doc.splitlines() if ln.strip())
    assert not (doc_counter - rich_counter), f"потеряны строки сводки: {dict(doc_counter - rich_counter)}"
    assert not (rich_counter - doc_counter), f"лишние строки: {dict(rich_counter - doc_counter)}"
    source_docs = [
        d for d in api.messages(CHAT, "sendDocument") if "protocol_source_" in d.payload["filename"]
    ]
    assert source_docs, "исходник приложен отдельным файлом"
    src = source_docs[0].payload["document"].decode("utf-8")
    assert "https://example.com/дом" in src


# ==== C6: короткая сводка — ровно один rich, исходник файлом ====


async def test_c05_short_protocol_single_rich_no_substitution(tmp_path):
    """Короткая сводка: 1 sendRichMessage; sendMessage-публикации нет;
    документом уходит только исходник."""
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path)
    add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    await close_at_deadline(app, clock)
    rich = rich_calls(api, CHAT)
    assert len(rich) == 1
    docs = api.messages(CHAT, "sendDocument")
    assert all("protocol_source_" in d.payload["filename"] for d in docs)
    msgs = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Актуализированный протокол" in (c.payload.get("text") or "")
    ]
    assert msgs == []


# ==== C7/C8: многочастность без висячих заголовков ====


async def test_c06_long_protocol_no_dangling_heading(tmp_path):
    """Длинная сводка: >=2 частей; каждая <=30000 симв.; ни одна часть не
    заканчивается heading-блоком; строки все на месте."""
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, long_protocol(n=230))
    add_all_questions(repo, sid, blocks, at=clock.now())
    await close_at_deadline(app, clock)
    parts = rich_calls(api, CHAT)
    assert len(parts) >= 2
    for c in parts:
        blocks_part = c.payload["rich_message"]["blocks"]
        flat = flat_text(blocks_part)
        assert len(flat) <= 30000
        assert blocks_part[-1].get("type") != "heading", "часть кончается заголовком"
    flat_all = "\n".join(flat_text(c.payload["rich_message"]["blocks"]) for c in parts)
    for i in range(1, 231):
        assert f"материал номер {i}" in flat_all
    # нумерация страниц — у каждой части
    for i, c in enumerate(parts, start=1):
        assert f"Сводка — часть {i} из {len(parts)}" in flat_text(
            c.payload["rich_message"]["blocks"]
        )


def test_c07_split_moves_heading_to_next_part():
    """Unit: part, переполнившийся перед heading'ом, не оставляет его в конце:
    заголовок переезжает в начало следующей части."""
    blocks: list[dict] = []
    # заполняем первую часть почти до лимита
    for i in range(1, 31):
        blocks.append(
            {
                "type": "list",
                "items": [
                    {
                        "label": str(i),
                        "value": i,
                        "blocks": [{"type": "paragraph", "text": f"{i}. " + "х" * 950}],
                    }
                ],
            }
        )
    # заголовок на границе
    blocks.append({"type": "heading", "text": "ОБСУЖДЕНИЯ", "size": 4})
    blocks.append(
        {
            "type": "list",
            "items": [
                {"label": "1", "value": 1, "blocks": [{"type": "paragraph", "text": "1. у"}]}
            ],
        }
    )
    parts = split_protocol_blocks(blocks, limit_blocks=400, limit_chars=30000)
    assert len(parts) >= 2
    for part in parts:
        assert part[-1].get("type") != "heading"
    heads_in_first = [b for b in parts[0] if b.get("type") == "heading"]
    assert not heads_in_first or parts[0].index(heads_in_first[-1]) < len(parts[0]) - 1


# ==== C10: preserve_check на полном цикле ====


async def test_c08_preserve_check_full_cycle(tmp_path):
    """preserve_check: все фрагменты ровно один раз, строки не потеряны."""
    protocol = PROTOCOL + (
        "\n6. Надо разобрать кладовку — Влад займётся в выходные.\n"
        "\nВне категорий: заметка про шум в подвале.\n"
    )
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(repo, sid, blocks, "кладовку", at=clock.now(), assignee_id=5002, assignee_name="Влад")
    await close_at_deadline(app, clock)
    snap = repo.get_snapshot(sid)
    assert snap is not None
    ok, problems = preserve_check(snap)
    assert ok, problems


def test_c09_build_blocks_richtext_concat_doublesource():
    """Инвариант flat_text_of: конкатенация rich-текста == renderer-текст
    построчно (мультимножество непустых строк)."""
    text = (
        "📋 Актуализированный протокол\n"
        "Собрание: 06.01.2026\n"
        "Актуализация: 13.01.2026 (МСК)\n"
        "Вопросов: 2\n"
        "Статусы: ✅ Сделано — 1 · ⚪ Нет ответа — 1\n"
        "\n"
        "ЗАДАЧИ\n"
        "\n"
        "1. Купить хлеб до пятницы.\n"
        "Ответственный: Ян\n"
        "Статус: ✅ Сделано\n"
        "Ответ: взял у Веры\n"
        "2. Починить кран.\n"
        "Ответственный: Влад\n"
        "Статус: ⚪ Нет ответа\n"
        "Ответ: — Опрос не доставлялся\n"
        "\n"
        "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ\n"
        "\n"
        "Вопросов в этом разделе нет.\n"
        "\n"
        "ОБСУЖДЕНИЯ\n"
        "\n"
        "Вопросов в этом разделе нет.\n"
        "\n"
        "КТО НЕ ОТВЕТИЛ\n"
        "\n"
        "Все, кому доставлялся опрос, ответили.\n"
    )
    blocks = build_protocol_blocks(text)
    flat = flat_text_of(blocks)
    src_counter = Counter(ln.strip() for ln in text.splitlines() if ln.strip())
    doc_counter = Counter(ln.strip() for ln in flat.splitlines() if ln.strip())
    assert doc_counter == src_counter, (
        f"+{dict(doc_counter - src_counter)} -{dict(src_counter - doc_counter)}"
    )
