"""Тесты протокола и рендеринга (ТЗ §31.8, §22)."""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.meeting.models import Completeness
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import (
    RICH_LIMIT_CHARS,
    build_rich_message,
    render_markdown,
    render_rich_json,
    render_strict_text,
)
from commune_secretary.yougile.config import COL_NEW_QUESTIONS
from commune_secretary.yougile.models import BoardEvent, EventType, MeetingPage, Task


def ts(msk: str) -> datetime:
    return datetime.fromisoformat(msk).astimezone(UTC)


PAGE = MeetingPage(
    page_uuid="p",
    title="Собрание 15.12.2026",
    content_markdown=(
        "Ведущий собрания: Илья\n\nПрисутствуют: Влад, Яся\nОпоздавшие:\nОтсутствуют: Аля\n\n"
        "Начало собрания: 21:52\nКонец собрания: 00:30\n\n"
        "## Дежурные пункты\n\n- [x] Проверка дежурства\n\n| Зона | Кто |\n| --- | --- |\n| Кухня | Ден |\n"
    ),
)


def _build(tasks_extra=None, events_extra=None, page=PAGE):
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
    if tasks_extra:
        tasks.update(tasks_extra)
    if events_extra:
        events += events_extra
    return MeetingBuilder().build(
        BuildInput(
            page=page,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories={"u1": events},
            data_origin="synthetic",
        )
    )


def test_section_order_fixed():
    out = _build()
    text = render_strict_text(out.doc)
    i_duty = text.index("I. Дежурные пункты")
    i_new = text.index("Новые вопросы")
    assert i_duty < i_new
    # нет отдельного перечня решений, дублирующего вопросы (ТЗ §21)
    assert "Перечень решений" not in text


def test_header_and_duties_preserved():
    out = _build()
    text = render_strict_text(out.doc)
    assert "Ведущий: Илья" in text
    assert "Опоздавшие: —" in text
    assert "[x] Проверка дежурства" in text
    assert "| Кухня | Ден |" in text


def test_solution_next_to_question_no_invented():
    out = _build()
    text = render_strict_text(out.doc)
    assert "Новый вопрос" in text
    assert "Решение текущего собрания" in text
    assert "https://yougile.com/team/example-team/#RNDM-100" in text


def test_no_link_no_invented_url():
    page = PAGE
    tasks = {
        "u1": Task(
            uuid="u1",
            public_id="RNDM-101",
            title="Без ссылки",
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
            page=page,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories={"u1": events},
            data_origin="synthetic",
        )
    )
    text = render_strict_text(out.doc)
    assert "Ссылка не подтверждена" in text
    assert "yougile.com/RNDM-101" not in text  # придуманный URL отсутствует


def test_limitations_block_has_no_internal_codes():
    """Дефект реконструкции 15.12: коды диагностики запрещены в protocol.md (ТЗ Q3 §B)."""
    page = MeetingPage(
        page_uuid="p",
        title="Собрание 15.12.2026",
        content_markdown=(
            "Ведущий собрания: Ведущий А\nПрисутствуют: Участник Б\nНачало собрания: 21:00\n"
        ),
    )
    tasks = {
        "u1": Task(
            uuid="u1",
            public_id="RNDM-110",
            title="Без решения",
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
            page=page,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories={"u1": events},
            data_origin="synthetic",
        )
    )
    md = render_markdown(out.doc)
    for code in ("DECISION_NOT_FOUND", "DECISION_VERSION_UNKNOWN", "MEETING_HEADER_CONFLICT"):
        assert code not in md
    assert "Ограничения документа" in md
    assert "Черновик" in md  # заметный блок о неполноте истории
    assert "Ссылка не подтверждена" not in md or "RNDM-110" in md


def test_empty_section_marked_by_proven_completeness():
    """Пустой раздел: полная полнота — «Нет зафиксированных вопросов», иначе честная формулировка."""
    out = _build()
    # только «Новые вопросы» заполнены; old/carried пусты при неполном источнике
    txt = render_strict_text(out.doc)
    assert "II. Старые вопросы" in txt
    assert "Зафиксированных вопросов в доступных данных нет" in txt
    assert "Нет зафиксированных вопросов" not in txt
    md = render_markdown(out.doc)
    assert "Зафиксированных вопросов в доступных данных нет" in md


def test_empty_section_complete_source():
    """Доказанно полный отбор → «Нет зафиксированных вопросов» (ТЗ Q3 §B)."""
    page = MeetingPage(
        page_uuid="p",
        title="Собрание 15.12.2026",
        content_markdown=(
            "Ведущий собрания: Ведущий А\nПрисутствуют: Участник Б\n"
            "Начало собрания: 21:00\nКонец собрания: 23:00\n"
        ),
    )
    out = MeetingBuilder().build(
        BuildInput(
            page=page,
            meeting_date="2026-12-15",
            board_events=[],
            tasks={},
            task_histories={},
            data_origin="synthetic",
            agenda_at_start={},
            agenda_at_start_complete=True,
            coverage_complete=True,
            source_complete=True,
            page_updated_at=ts("2026-12-16T05:00:00+03:00"),
        )
    )
    assert out.model.completeness is Completeness.COMPLETE
    txt = render_strict_text(out.doc)
    assert "Нет зафиксированных вопросов" in txt


def test_decision_class_labels():
    """Метки классов решения по ТЗ Q3 §B: предыдущая запись, кандидат, не зафиксировано."""
    out = _build()
    txt = render_strict_text(out.doc)
    # описание «15.12 Решение текущего собрания» — датированная запись текущего собрания
    assert "Решение текущего собрания" in txt
    assert "Предыдущее решение" not in txt
    assert "Кандидат записанного решения" not in txt


def test_agenda_only_unconfirmed_and_unknown_blocks():
    """ТЗ Q3 §B: компактный подраздел повестки и блоки неопределённостей."""

    from commune_secretary.meeting.models import (
        DecisionKind,
        Disposition,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-15",
        header=MeetingHeader(meeting_date="2026-12-15"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(task_uuid="a", public_id="RNDM-1", title="Повестка"),
                section=Section.OLD_QUESTIONS,
                origin=QuestionOrigin.OLD,
                membership=Membership.AGENDA_ONLY,
                disposition=Disposition.UNKNOWN,
                decision_kind=DecisionKind.NOT_RECORDED,
            ),
            Question(
                card=TaskCard(task_uuid="b", public_id="RNDM-2", title="Неизвестная категория"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.UNKNOWN,
                membership=Membership.CONFIRMED,
                decision_kind=DecisionKind.NOT_RECORDED,
            ),
            Question(
                card=TaskCard(task_uuid="c", public_id="RNDM-3", title="Сомнительная"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.NEW,
                membership=Membership.UNCERTAIN,
                decision_kind=DecisionKind.NOT_RECORDED,
            ),
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-15"),
    )
    doc = ProtocolDoc(meeting=m, generated_from_version="test")
    txt = render_strict_text(doc)
    md = render_markdown(doc)
    rich = str(render_rich_json(doc))
    assert "В повестке без зафиксированной обработки" in txt
    assert "Категория не подтверждена:" in txt
    assert "Не удалось подтвердить принадлежность:" in txt
    for s in (txt, md, rich):
        assert "Повестка" in s
        assert "Неизвестная категория" in s
        assert "Сомнительная" in s


def test_html_escaped_in_rich():
    tasks = {
        "u1": Task(
            uuid="u1",
            public_id="RNDM-102",
            title="<script>alert(1)</script>Инъекция",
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
    rich = build_rich_message(out.doc)
    s = str(rich.rich_message)
    # Literal RichText: '<script>' is plain text in JSON blocks, not HTML
    # markup and must not be double-escaped into visible entities.
    assert "<script>" in s
    assert "&lt;script&gt;" not in s


def test_all_formats_from_one_model():
    out = _build()
    txt = render_strict_text(out.doc)
    md = render_markdown(out.doc)
    rich = render_rich_json(out.doc)
    # одинаковые сущности во всех форматах
    assert "Новый вопрос" in txt and "Новый вопрос" in md
    rich_s = str(rich)
    assert "Новый вопрос" in rich_s


def test_rich_payload_no_token():
    rich = render_rich_json(_build().doc)
    assert "method" in rich and "rich_message" in rich
    assert "token" not in str(rich).lower()


def test_long_protocol_not_truncated_flagged():
    """Превышение лимита фиксируется, документ сохраняется целиком (ТЗ §22.2)."""
    long_desc = "15.12 " + "Очень длинное решение " * 1500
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
    if rb.exceeds_limits:
        payload = render_rich_json(out.doc)
        assert any("RICH_PAYLOAD_LIMIT_EXCEEDED" in w for w in payload.get("warnings", []))
        # полный текст сохранён
        assert "Очень длинное решение" in str(payload)
    assert len(render_strict_text(out.doc)) > 1000


def test_completeness_partial_marked_not_complete():
    """Неизвестный конец -> partial, не complete (ТЗ §21.4)."""
    page = MeetingPage(
        page_uuid="p",
        title="Собрание 15.12.2026",
        content_markdown="Ведущий собрания: X\nПрисутствуют: Y\nНачало собрания: 21:00\n",
    )
    out = _build(page=page)
    assert out.model.completeness is Completeness.PARTIAL


def test_rich_limits_constants_match_verified_api():
    assert RICH_LIMIT_CHARS == 32768


def test_decision_line_with_html_tags_equivalent_in_rich():
    """Q3.1: строка решения (candidate с HTML-тегами в дословном тексте)
    присутствует во всех трёх представлениях одинаково (RNDM-149)."""
    tasks = {
        "u1": Task(
            uuid="u1",
            public_id="RNDM-149",
            title="Бан марины",
            description="<p>Забанили. Участник В напишет.</p>",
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
        ),
        BoardEvent(
            event_id="e2",
            timestamp=ts("2026-12-16T00:27:00+03:00"),
            task_uuid="u1",
            event_type=EventType.TASK_DESCRIPTION_CHANGED,
        ),
    ]
    out = MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories={"u1": events[:1]},  # история без сигнала версий описания
            data_origin="synthetic",
        )
    )
    assert out.model.questions[0].decision_kind.name == "CANDIDATE_CURRENT"
    # исходное описание неприкосновенно, отображаемый HTML преобразован
    assert out.model.questions[0].card.description == "<p>Забанили. Участник В напишет.</p>"
    line = "Запись в карточке (датировка не подтверждена): Забанили. Участник В напишет."
    from commune_secretary.experimental.cli import _comparison_report, _flat_rich_text

    txt = render_strict_text(out.doc)
    md = render_markdown(out.doc)
    rich_flat = _flat_rich_text(render_rich_json(out.doc))
    for s in (txt, md, rich_flat):
        assert line in s  # читаемый текст без HTML-тегов, эквивалентно во всех форматах
        assert "<p>" not in s
    assert "&lt;p&gt;" not in rich_flat
    rep = _comparison_report(out)
    assert rep["identical"] is True, rep["issues"]


def test_not_recorded_decision_present_in_all_views():
    """Q3.1: класс not_recorded — метка «Решение не зафиксировано» во всех
    трёх представлениях (полный источник)."""
    tasks = {
        "u1": Task(
            uuid="u1",
            public_id="RNDM-150",
            title="Без записи решения",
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
    assert out.model.questions[0].decision_kind.name == "NOT_RECORDED"
    label = "Решение не зафиксировано"
    from commune_secretary.experimental.cli import _comparison_report, _flat_rich_text

    for s in (
        render_strict_text(out.doc),
        render_markdown(out.doc),
        _flat_rich_text(render_rich_json(out.doc)),
    ):
        assert label in s
    rep = _comparison_report(out)
    assert rep["identical"] is True, rep["issues"]
