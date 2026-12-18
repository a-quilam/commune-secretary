"""ТЗ Q3 §C: контракт Rich payload экспериментального рендерера.

Проверяется против официальной документации Bot API (core.telegram.org/
bots/api/rich-messages, прочитана 18.12.2026), а не против собственного
валидатора прежней схемы:
  * InputRichBlockParagraph {type:"paragraph", text: RichText};
  * InputRichBlockSectionHeading {type:"heading", text, size 1..6};
  * InputRichBlockDivider {type:"divider"};
  * RichText — строка | массив RichText | объект RichText*;
  * ссылка — {"type":"url","text":...,"url":...}, жирный — {"type":"bold"};
  * узла {"type":"plain"} НЕ существует (живой дефект 16.11.2026);
  * лимиты: 32768 UTF-8 символов, 500 блоков; длинный документ не обрезается.
"""

from __future__ import annotations

import json

from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import (
    RICH_LIMIT_BLOCKS,
    RICH_LIMIT_CHARS,
    build_rich_message,
    render_rich_json,
)
from commune_secretary.tg.rich_adapter import flat_text_of, split_protocol_blocks
from commune_secretary.yougile.config import COL_NEW_QUESTIONS
from commune_secretary.yougile.models import BoardEvent, EventType, MeetingPage, Task

RICH_TEXT_TYPES = {"bold", "url"}


def ts(msk: str):
    from datetime import UTC, datetime

    return datetime.fromisoformat(msk).astimezone(UTC)


PAGE = MeetingPage(
    page_uuid="p",
    title="Собрание 15.12.2026",
    content_markdown=(
        "Ведущий собрания: Борис\n\nПрисутствуют: Глеб, Кира\n\n"
        "Начало собрания: 21:52\nКонец собрания: 00:30\n\n"
        "- [x] Проверка дежурства\n"
    ),
)


def _doc():
    tasks = {
        "u1": Task(
            uuid="u1",
            public_id="RNDM-100",
            title="Новый вопрос",
            description="15.12 Решение текущего собрания",
            column_id=COL_NEW_QUESTIONS,
            created_at=ts("2026-12-16T00:21:00+03:00"),
            url="https://yougile.com/team/example-team/#RNDM-100",
        ),
    }
    events = [
        BoardEvent(
            event_id="e1",
            timestamp=ts("2026-12-16T00:21:00+03:00"),
            task_uuid="u1",
            event_type=EventType.TASK_CREATED,
        ),
    ]
    out = MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories={"u1": events},
            data_origin="synthetic",
        )
    )
    return out.doc


def _walk_rich_text(node, seen_types: set):
    """RichText: строка | массив | объект известного типа с полем text."""
    if isinstance(node, str):
        return
    if isinstance(node, list):
        for x in node:
            _walk_rich_text(x, seen_types)
        return
    if isinstance(node, dict):
        t = node.get("type")
        assert t in RICH_TEXT_TYPES, f"unknown RichText node type: {t!r}"
        assert "text" in node, f"RichText node without text: {node!r}"
        seen_types.add(t)
        if t == "url":
            assert isinstance(node.get("url"), str) and node["url"]
        _walk_rich_text(node["text"], seen_types)


def test_blocks_match_official_inputrichblock_contract():
    rb = build_rich_message(_doc())
    seen: set = set()
    for b in rb.rich_message["blocks"]:
        t = b.get("type")
        assert t in {"paragraph", "heading", "divider"}, t
        if t in ("paragraph", "heading"):
            _walk_rich_text(b["text"], seen)
        if t == "heading":
            assert isinstance(b.get("size"), int) and 1 <= b["size"] <= 6
        assert "elements" not in b and "level" not in b  # прежняя схема не допускается
    assert seen  # жирные ярлыки и ссылки реально используются


def test_no_plain_nodes_anywhere():
    payload = render_rich_json(_doc())
    assert '"type": "plain"' not in json.dumps(payload, ensure_ascii=False)
    assert '"type":"plain"' not in json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def test_rich_flat_text_keeps_content():
    payload = render_rich_json(_doc())
    flat = flat_text_of(payload["rich_message"]["blocks"])
    assert "Новый вопрос" in flat
    assert "RNDM-100" in flat  # видимый ID
    raw = json.dumps(payload, ensure_ascii=False)
    assert "https://yougile.com/team/example-team/#RNDM-100" in raw  # ссылка — узел url
    assert "Решение текущего собрания" in flat
    assert "[x] Проверка дежурства" in flat


def test_link_is_url_node_with_visible_id():
    rb = build_rich_message(_doc())
    url_nodes = [
        b["text"][0]
        for b in rb.rich_message["blocks"]
        if b.get("type") == "paragraph" and isinstance(b.get("text"), list)
        for x in b["text"]
        if isinstance(x, dict) and x.get("type") == "url"
    ]
    assert url_nodes, "ссылка карточки должна быть узлом url"
    node = url_nodes[0]
    assert node["url"].startswith("https://")
    assert node["text"] == "RNDM-100"  # видимый ID сохранён


def test_split_interop_no_text_loss():
    """Блоки совместимы с публикационным слоем: деление на части без потери текста."""
    rb = build_rich_message(_doc())
    whole = flat_text_of(rb.rich_message["blocks"])
    parts = split_protocol_blocks(rb.rich_message["blocks"])
    assert sum(len(flat_text_of(p)) for p in parts) >= len(whole.replace("\n", ""))
    joined = "\n".join(flat_text_of(p) for p in parts)
    for line in (ln for ln in whole.split("\n") if ln.strip()):
        assert line in joined


def test_limits_constants_match_official_docs():
    assert RICH_LIMIT_CHARS == 32768
    assert RICH_LIMIT_BLOCKS == 500


def test_long_document_not_truncated():
    long_desc = "15.12 " + "Очень длинное решение " * 3000
    tasks = {
        "u1": Task(
            uuid="u1",
            public_id="RNDM-103",
            title="Длинный",
            description=long_desc,
            column_id=COL_NEW_QUESTIONS,
            created_at=ts("2026-12-16T00:21:00+03:00"),
        ),
    }
    events = [
        BoardEvent(
            event_id="e1",
            timestamp=ts("2026-12-16T00:21:00+03:00"),
            task_uuid="u1",
            event_type=EventType.TASK_CREATED,
        )
    ]
    out = MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories={"u1": events},
            data_origin="synthetic",
        )
    )
    rb = build_rich_message(out.doc)
    payload = render_rich_json(out.doc)
    assert "Очень длинное решение" in json.dumps(payload, ensure_ascii=False)
    if rb.exceeds_limits:
        assert any("RICH_PAYLOAD_LIMIT_EXCEEDED" in w for w in payload.get("warnings", []))
