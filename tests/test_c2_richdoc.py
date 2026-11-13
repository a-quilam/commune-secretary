"""Пакет C: настоящий Rich Message итогового протокола — визуальная структура.

C1  заголовок документа — heading size 2; шапка протокола — paragraph'ы;
C2  разделы — heading size 4 («Задачи:», «Обсуждения:», «Коллективные решения:»);
C3  пункты — list с value = номер; статусные строки и комментарии — в том же
    item, bold-шапка + plain-остаток (не всё bold);
C4  многострочный пункт: все строки в ТОМ ЖЕ item (продолжение не отрывается);
C5  строки исходника (URL, повторы) сохраняются ровно один раз;
C6  короткий протокол: ровно один sendRichMessage, без sendDocument/sendMessage;
C7  длинный протокол: несколько частей; каждая часть <= 30000 симв.; ни одна
    часть не заканчивается heading'ом (нет «висячих» заголовков);
C8  перенос заголовка на границе частей: heading в начале следующей части;
C9  use_rich="on" успех: sendMessage-публикации нет (молчаливой подмены нет);
C10 preserve_check инварианты на богатом протоколе (3 категории+комментарии).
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
    """Заголовок документа — heading size 2; «Задачи:»/«Обсуждения:»/
    «Коллективные решения:» — heading size 4; шапка — не заголовок."""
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
    assert by_text.get("Задачи:") == 4
    assert by_text.get("Обсуждения:") == 4
    assert by_text.get("Коллективные решения:") == 4
    doc_head = next(b for b in heads if "Актуализированный протокол" in b["text"])
    assert doc_head["size"] == 2
    # шапка протокола — paragraph'ы, не headings
    assert not any(
        b.get("type") == "heading" and "Присутствовали" in (b.get("text") or "") for b in all_blocks
    )


# ==== C3: списки, статусы, точечный bold ====


async def test_c02_numbered_items_with_status_in_item(tmp_path):
    """Пункты-задачи — list items со value; статусная строка в том же item;
    статус — bold-шапка + plain-остаток (не «всё bold»)."""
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
    assert vals == [1, 2, 3, 4, 5], "value = перенумерованные номера пунктов"
    # вопрос отвечен только у первых двух: у остальных «Нет ответа»
    done_item = next(it for it in items if NEEDLES[0] in flat_text(it["blocks"]))
    # статус и комментарий в том же item
    item_flat = flat_text(done_item["blocks"])
    assert "✅ Сделано. Ответственный: Ян" in item_flat
    assert "Комментарий: взял деньги у Веры" in item_flat
    # bold только на «шапке»: статусный параграф — RichText [bold, plain]
    rich_paras = [pb for pb in done_item["blocks"] if isinstance(pb.get("text"), list)]
    assert rich_paras, "статусные строки размечены RichText"
    for pb in rich_paras:
        nodes = pb["text"]
        assert nodes[0]["type"] == "bold"
        assert len(nodes) >= 2, "не всё bold: есть plain-остаток"
        assert all(len(n["text"]) > 0 for n in nodes)


# ==== C4: многострочные пункты ====


async def test_c03_multiline_item_stays_in_item(tmp_path):
    """Продолжение многострочного пункта остаётся в том же list-item."""
    protocol = PROTOCOL + (
        "\n6. Нужно провести большую уборку в зале и на кухне\n"
        "перед приходом гостей в субботу,\n"
        "расписать дежурства по дням недели.\n"
    )
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(repo, sid, blocks, "уборку", at=clock.now(), assignee_id=5003, assignee_name="Яся")
    await close_at_deadline(app, clock)
    all_blocks: list[dict] = []
    for c in rich_calls(api, CHAT):
        all_blocks.extend(c.payload["rich_message"]["blocks"])
    items = [it for b in all_blocks if b.get("type") == "list" for it in b["items"]]
    clean_item = next(it for it in items if "уборку" in flat_text(it["blocks"]))
    item_flat = flat_text(clean_item["blocks"])
    assert "перед приходом гостей в субботу," in item_flat
    assert "расписать дежурства по дням недели." in item_flat
    # строка-продолжение не стала отдельным paragraph-блоком верхнего уровня
    top_flat = [flat_text([b]) for b in all_blocks if b.get("type") == "paragraph"]
    assert not any("перед приходом гостей" in t for t in top_flat)


# ==== C5: сохранность строк и URL ====


async def test_c04_lines_and_url_exactly_once(tmp_path):
    """Каждая непустая строка документа есть в rich-тексте ровно один раз; URL не искажён."""
    protocol = PROTOCOL + "\n6. Нужно прочитать регламент по ссылке https://example.com/дом до среды.\n"
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    await close_at_deadline(app, clock)
    rows = [o for o in repo.outbox_by_session(sid) if o["kind"] == "final_protocol"]
    doc = rows[0]["payload"]["text"]
    rich_doc = "\n".join(flat_text(c.payload["rich_message"]["blocks"]) for c in rich_calls(api, CHAT))
    doc_counter = Counter(ln.strip() for ln in doc.splitlines() if ln.strip())
    rich_counter = Counter(ln.strip() for ln in rich_doc.splitlines() if ln.strip())
    missing = doc_counter - rich_counter
    missing.pop("—", None)
    assert not missing, f"потеряны строки документа: {dict(missing)}"
    extra = rich_counter - doc_counter
    assert not extra, f"лишние строки: {dict(extra)}"
    assert "https://example.com/дом" in rich_doc


# ==== C6/C9: короткий протокол — ровно один rich, без подмен ====


async def test_c05_short_protocol_single_rich_no_substitution(tmp_path):
    """Короткий протокол: 1 sendRichMessage; sendDocument и sendMessage-публикации нет."""
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path)
    add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    await close_at_deadline(app, clock)
    rich = rich_calls(api, CHAT)
    assert len(rich) == 1
    assert api.messages(CHAT, "sendDocument") == []
    msgs = [
        c
        for c in api.messages(CHAT, "sendMessage")
        if "Актуализированный протокол" in (c.payload.get("text") or "")
    ]
    assert msgs == []


# ==== C7/C8: многочастность без висячих заголовков ====


async def test_c06_long_protocol_no_dangling_heading(tmp_path):
    """Длинный протокол: >=2 частей; каждая <=30000 симв.; ни одна часть не
    заканчивается heading-блоком; строки все на месте."""
    from tests.test_e_publish import long_protocol

    protocol = long_protocol(n=230)
    app, repo, clock, api, sid, blocks = await seed_full(tmp_path, protocol)
    add_question(
        repo,
        sid,
        blocks,
        "материал номер 3",
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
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
                    {"blocks": [{"type": "paragraph", "text": f"{i}. " + "х" * 950}], "value": i}
                ],
            }
        )
    # заголовок на границе
    blocks.append({"type": "heading", "text": "Обсуждения:", "size": 4})
    blocks.append({"type": "list", "items": [{"blocks": [{"type": "paragraph", "text": "1. у"}]}]})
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
        "📋 Актуализированный протокол — 13.01.2026\n"
        "\n"
        "Протокол собрания 6 января\n"
        "Присутствовали: Ян, Влад\n"
        "\n"
        "Задачи:\n"
        "\n"
        "1. Купить хлеб до пятницы.\n"
        "✅ Сделано. Ответственный: Ян\n"
        "Комментарий: взял у Веры\n"
        "2. Починить кран.\n"
        "⚪ Нет ответа. Ответственный: Влад\n"
        "\n"
        "—\n"
        "Собрано «Распределённым секретарём коммуны». Полный исходный текст протокола включён без изменений.\n"
    )
    blocks = build_protocol_blocks(text)
    flat = flat_text_of(blocks)
    src_counter = Counter(ln.strip() for ln in text.splitlines() if ln.strip())
    doc_counter = Counter(ln.strip() for ln in flat.splitlines() if ln.strip())
    src_counter.pop("—", None)
    assert doc_counter == src_counter
