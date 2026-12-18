"""Точечные исправления раздела 6 мандата: KB-страницы, шапка, HTML описаний."""

from __future__ import annotations

from datetime import datetime

from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.readable import html_to_readable
from commune_secretary.meeting.rendering import (
    build_rich_message,
    render_markdown,
    render_strict_text,
)
from commune_secretary.yougile.models import BoardEvent, EventType, MeetingPage, Task

COL_NEW = "04f52f1b-3569-4bf6-aaab-6b3d6cd963ed"


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def page(header: str = "") -> MeetingPage:
    return MeetingPage(
        page_uuid="meeting-page",
        title="Собрание 22.12.2026",
        content_markdown=(
            header
            or (
                "Ведущий собрания: Вед\n"
                "Присутствуют: Аня, Боря\n"
                "Начало собрания: 21:52\n"
                "Конец собрания: 00:30\n"
            )
        ),
    )


def test_html_to_readable_paragraphs_entities_and_script_safety():
    raw = "<p>Решение &amp; итог.</p><p>Второй <b>абзац</b>.</p><script>alert(1)</script>"
    out = html_to_readable(raw)
    assert "Решение & итог." in out
    assert "Второй абзац." in out
    assert "alert" not in out
    assert "<" not in out
    assert html_to_readable("**Markdown** и текст") == "**Markdown** и текст"


def test_kb_page_event_excluded_from_questions_but_kept_in_diagnostics():
    kb_page_uuid = "synthetic-known-page-uuid"
    normal = Task(
        uuid="task-1",
        public_id="SYN-1",
        title="Обычная карточка",
        description="<p>Решение &amp; итог.</p><p>Второй абзац.</p>",
        column_id=COL_NEW,
        created_at=ts("2026-12-22T22:10:00+03:00"),
        raw={},
    )
    events = [
        BoardEvent(
            event_id="e-page",
            timestamp=ts("2026-12-22T22:05:00+03:00"),
            task_uuid=kb_page_uuid,
            event_type=EventType.TASK_CREATED,
            raw_event={"changedObjectType": "page"},
        ),
        BoardEvent(
            event_id="e-task",
            timestamp=ts("2026-12-22T22:10:00+03:00"),
            task_uuid="task-1",
            event_type=EventType.TASK_CREATED,
        ),
    ]
    out = MeetingBuilder().build(
        BuildInput(
            page=page(),
            meeting_date="2026-12-22",
            board_events=events,
            tasks={"task-1": normal},
            task_histories={"task-1": [events[1]]},
            data_origin="synthetic",
            known_page_uuids={kb_page_uuid},
        )
    )
    assert out.model is not None
    assert len(out.model.questions) == 1
    assert out.model.questions[0].card.task_uuid == "task-1"
    # исходный текст описания не изменён
    assert out.model.questions[0].card.description == (
        "<p>Решение &amp; итог.</p><p>Второй абзац.</p>"
    )
    assert any(x["task_uuid"] == kb_page_uuid for x in out.excluded)
    assert any(e.get("code") == "NON_TASK_ENTITY_EXCLUDED" for e in out.diagnostics.entries)

    txt = render_strict_text(out.doc)
    md = render_markdown(out.doc)
    rich = build_rich_message(out.doc).rich_message
    rich_text = str(rich)
    for rendered in (txt, md):
        assert "Решение & итог." in rendered
        assert "Второй абзац." in rendered
        assert "<p>" not in rendered
        assert "synthetic-known-page-uuid" not in rendered
    assert "Решение & итог." in rich_text


def test_header_unknown_blocks_notes_and_missing_fields_not_proven_absent():
    header_text = (
        "Ведущий собрания: Вед\n"
        "Отсутствуют: Вед, Аня\n"
        "Опоздавшие(отписаны): Боря\n"
        "Начало собрания: около десяти\n"
        "Конец собрания: 01:15\n"
    )
    out = MeetingBuilder().build(
        BuildInput(
            page=page(header_text),
            meeting_date="2026-12-22",
            board_events=[],
            tasks={},
            task_histories={},
            data_origin="synthetic",
        )
    )
    assert out.model is not None
    h = out.model.header
    assert "Опоздавшие(отписаны): Боря" in [b["line"] for b in h.unknown_blocks]
    assert h.late == [] and h.late_field_present is False
    assert h.start_time is None and h.start_time_raw == "около десяти"
    txt = render_strict_text(out.doc)
    md = render_markdown(out.doc)
    rich = str(build_rich_message(out.doc).rich_message)
    for rendered in (txt, md, rich):
        assert "Примечания к шапке:" in rendered
        assert "Опоздавшие(отписаны): Боря" in rendered
        assert "ведущий указан также среди отсутствующих" in rendered
        assert "не распознано: около десяти" in rendered
        # отсутствующее поле не выдаётся за доказанное «—»
        assert "Опоздавшие: —" not in rendered
    assert "Присутствовали: не записано" in txt
    assert "Опоздавшие: не записано" in txt
    # исходные значения сохранены, включая обоих в «Отсутствуют»
    assert h.host == "Вед"
    assert "Аня" in h.absent and "Вед" in h.absent
