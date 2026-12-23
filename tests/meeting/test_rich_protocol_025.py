"""Synthetic tests for meeting.rich_protocol (mandate 0.2.5, card 3/5).

All ids, names and sums are invented; meeting date and public IDs are synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from commune_secretary.meeting import rich_protocol as rich_protocol_module
from commune_secretary.meeting.models import (
    Completeness,
    Decision,
    DecisionKind,
    Disposition,
    DutyBlock,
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
from commune_secretary.meeting.rendering import AGENDA_SUBSECTION_TITLE
from commune_secretary.meeting.rich_protocol import (
    COVERAGE_WARNING,
    DUTY_TITLE,
    UNCERTAIN_HEADING,
    build_full_rich_message,
    build_rich_protocol,
    build_rich_units,
    coverage_warning,
    question_digest_key,
    question_evidence,
    render_digest_strict_text,
)
from commune_secretary.publication_adapter import question_blocks
from commune_secretary.publication_blocks import visible_text
from commune_secretary.publication_delivery import measure_message
from commune_secretary.yougile.models import CardCoverage

TEAM_BASE = "https://yougile.com/team/syn-base"
UUID_1 = "11111111-1111-4111-8111-111111111111"
UUID_2 = "22222222-2222-4222-8222-222222222222"
UUID_3 = "33333333-3333-4333-8333-333333333333"
STICKER_STATUS_UUID = "aaaaaaaa-1111-4111-8111-111111111111"
STICKER_OWNER_UUID = "bbbbbbbb-2222-4222-8222-222222222222"
MSK = UTC  # datetime values are synthetic; only formatting matters here


@pytest.fixture(autouse=True)
def _synthetic_sticker_mapping(monkeypatch):
    # Тест не должен зависеть от реальных config-UUID стикеров проекта.
    monkeypatch.setattr(rich_protocol_module, "STATUS_STICKER_UUID", STICKER_STATUS_UUID)
    monkeypatch.setattr(rich_protocol_module, "OWNER_STICKER_UUID", STICKER_OWNER_UUID)


def _coverage(uuid: str, **overrides) -> CardCoverage:
    data: dict = dict(
        card_uuid=uuid,
        card_fetched=True,
        history_fetched=True,
        interval_covered=True,
        description_available=True,
        chat_available=True,
        header_version_available=True,
        errors=[],
    )
    data.update(overrides)
    return CardCoverage(**data)


def _card(uuid: str, public_id: str, title: str, description: str, **overrides) -> TaskCard:
    data: dict = dict(
        task_uuid=uuid,
        public_id=public_id,
        title=title,
        description=description,
    )
    data.update(overrides)
    return TaskCard(**data)


def _q1() -> Question:
    description = (
        "10.04 Решение: Выделить 1000₽ на полив газона.\n\n"
        "| Кто | Сумма |\n"
        "| --- | --- |\n"
        "| Иван | 1000₽ |"
    )
    card = _card(
        UUID_1,
        "AAA-1",
        "Полив газона",
        description,
        stickers={
            STICKER_STATUS_UUID: "готово",
            STICKER_OWNER_UUID: "Иван",
        },
    )
    return Question(
        card=card,
        section=Section.OLD_QUESTIONS,
        origin=QuestionOrigin.OLD,
        membership=Membership.CONFIRMED,
        disposition=Disposition.IN_PROGRESS,
        decisions=[
            Decision(
                text="Выделить 1000₽ на полив газона.",
                source_type="description",
                task_uuid=UUID_1,
                task_public_id="AAA-1",
                recorded_date="10.04",
                belongs_to="current",
                kind=DecisionKind.CONFIRMED_CURRENT,
            )
        ],
        decision_kind=DecisionKind.CONFIRMED_CURRENT,
        order_key=(1,),
    )


def _q2() -> Question:
    description = "Возможно, перенести полив на вечер."
    card = _card(UUID_2, "BBB-2", "Перенос полива", description)
    return Question(
        card=card,
        section=Section.NEW_QUESTIONS,
        origin=QuestionOrigin.UNKNOWN,
        membership=Membership.UNCERTAIN,
        disposition=Disposition.UNKNOWN,
        decisions=[
            Decision(
                text="Возможно, перенести полив на вечер.",
                source_type="comment",
                task_uuid=UUID_2,
                task_public_id="BBB-2",
                belongs_to="unknown",
                kind=DecisionKind.DATE_UNKNOWN,
            )
        ],
        decision_kind=DecisionKind.DATE_UNKNOWN,
        order_key=(2,),
    )


def _doc(*, questions=None, header=None, duties=None, coverage_complete=True):
    model = MeetingModel(
        page_uuid=UUID_3,
        meeting_date="2031-04-05",
        header=header
        or MeetingHeader(
            meeting_date="2031-04-05",
            host="Мария",
            present=["Иван", "Мария"],
            present_field_present=True,
            start_time="21:00",
            end_time="22:00",
            start_time_state="ok",
            end_time_state="ok",
        ),
        duties=duties if duties is not None else [DutyBlock(kind="paragraph", text="Проверить полив.")],
        questions=list(questions) if questions is not None else [_q1(), _q2()],
        boundaries=TimeBoundaries(
            meeting_date="2031-04-05",
            start=datetime(2031, 4, 5, 18, 0, tzinfo=MSK),
            end=datetime(2031, 4, 5, 19, 0, tzinfo=MSK),
            end_known=True,
        ),
        completeness=Completeness.COMPLETE if coverage_complete else Completeness.PARTIAL,
        source_complete=bool(coverage_complete),
        historical_version="as_of_verified",
    )
    coverage = (
        {UUID_1: _coverage(UUID_1), UUID_2: _coverage(UUID_2)}
        if coverage_complete
        else {UUID_1: _coverage(UUID_1, chat_available=False, errors=["chat_unavailable"]), UUID_2: _coverage(UUID_2)}
    )
    return ProtocolDoc(
        meeting=model,
        generated_from_version="0.2.5-synthetic",
    ), coverage


def test_rich_protocol_025_wide_table_note_is_excluded_from_strict_text():
    cols = "| " + " | ".join(f"К{i}" for i in range(21)) + " |"
    sep = "| " + " | ".join("---" for _ in range(21)) + " |"
    row = "| " + " | ".join(f"У{i}" for i in range(21)) + " |"
    doc, coverage = _doc(duties=[DutyBlock(kind="table", text=cols + "\n" + sep + "\n" + row)])
    strict = render_digest_strict_text(doc, coverage=coverage, team_base=TEAM_BASE)
    assert "приложен файлом" not in strict
    assert "К0" in strict and "У20" in strict
    rich_text = visible_text(build_full_rich_message(doc, coverage=coverage, team_base=TEAM_BASE))
    assert "20 столбцов" in rich_text


def _all_nodes(message: dict):
    for block in message.get("blocks", []):
        yield block
        yield from block.get("blocks", [])


def _urls(message: dict) -> list[str]:
    out: list[str] = []

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if node.get("type") == "url" and node.get("url"):
                out.append(str(node["url"]))
            for value in node.values():
                walk(value)

    walk(message)
    return out


def test_header_carries_date_time_notes_and_single_warning_at_top():
    header = MeetingHeader(
        meeting_date="2031-04-05",
        host="Мария",
        present=["Иван", "Мария"],
        present_field_present=True,
        start_time="21:00",
        end_time="22:00",
        start_time_note="и ремонт",
        start_time_state="note",
        end_time_state="ok",
        conflicts=["host listed as absent"],
    )
    doc, coverage = _doc(header=header)
    message = build_full_rich_message(doc, coverage=coverage, team_base=TEAM_BASE)
    text = visible_text(message)
    assert "5 апреля 2031" in text
    assert "21:00 (и ремонт)–22:00" in text
    assert "Ведущий: Мария" in text
    assert "Присутствовали (2): Иван, Мария" in text
    assert "Предупреждение: ведущий указан также среди отсутствующих." in text
    assert sum(1 for b in _all_nodes(message) if visible_text(b).startswith("Внимание")) == 0


def test_rich_question_has_clickable_title_summary_separate_decision_status_and_details():
    doc, coverage = _doc()
    message = build_full_rich_message(doc, coverage=coverage, team_base=TEAM_BASE)
    blocks = message["blocks"]
    title_blocks = [
        b
        for b in blocks
        if b.get("type") == "paragraph" and "Полив газона" in visible_text(b)
    ]
    assert title_blocks, "question title paragraph not found"
    assert _urls(title_blocks[0]) == [f"{TEAM_BASE}/#AAA-1"]
    assert title_blocks[0]["text"]["type"] == "url"
    assert "Подробнее" in visible_text(message)
    text = visible_text(message)
    assert "Решение: Выделить 1000₽ на полив газона." in text
    assert "в работе · Иван" in text

    # summary is a separate one-sentence paragraph distinct from «Решение:»
    idx = blocks.index(title_blocks[0])
    summary_block = blocks[idx + 1]
    assert summary_block["type"] == "paragraph"
    summary = visible_text(summary_block)
    assert "1000₽" in summary
    assert not summary.startswith("Решение:") and "\n" not in summary
    decision_block = blocks[idx + 2]
    assert visible_text(decision_block) == "Решение: Выделить 1000₽ на полив газона."
    status_block = blocks[idx + 3]
    assert visible_text(status_block) == "в работе · Иван"

    # native table and original records/dates inside details
    details_nodes = [b for b in _all_nodes(message) if b.get("type") == "details"]
    detail = next(d for d in details_nodes if d["summary"] == "Подробнее")
    assert any(b.get("type") == "table" for b in detail["blocks"])
    detail_text = visible_text(detail)
    assert "10.04" in detail_text and "Кто | Сумма" in detail_text and "Иван | 1000₽" in detail_text
    assert "Обсудили" not in detail_text  # description has only the decision and table


def test_status_and_service_labels_absent_when_not_relevant():
    doc, coverage = _doc()
    message = build_full_rich_message(doc, coverage=coverage, team_base=TEAM_BASE)
    text = visible_text(message)
    # second question has no disposition and no stickers → no status line
    assert "обсуждено" not in text and "Ответственный:" not in text
    # §5: no per-question service labels
    for forbidden in (
        "Решение не зафиксировано",
        "Не удалось установить запись решения",
        "Категория вопроса не подтверждена",
        "датировка записи не подтверждена:",
        "Итог в YouGile:",
    ):
        assert forbidden not in text


def test_shared_headings_group_uncertain_and_agenda_without_per_question_labels():
    q_agenda = Question(
        card=_card(UUID_3, "CCC-3", "Согласовать смету", "Обсудить смету на 2000₽."),
        section=Section.CARRIED_QUESTIONS,
        origin=QuestionOrigin.CARRIED,
        membership=Membership.AGENDA_ONLY,
        order_key=(3,),
    )
    doc, coverage = _doc(questions=[_q1(), _q2(), q_agenda])
    message = build_full_rich_message(doc, coverage=coverage, team_base=TEAM_BASE)
    text = visible_text(message)
    assert AGENDA_SUBSECTION_TITLE in text
    assert UNCERTAIN_HEADING in text
    assert "Категория вопроса не подтверждена" not in text
    assert "Запись в карточке (датировка не подтверждена): Возможно, перенести полив на вечер." in text
    assert "Согласовать смету" in text
    assert f"{TEAM_BASE}/#CCC-3" in _urls(message)


def test_details_preserves_ambiguous_and_conflicting_records_and_dates():
    q = _q2()
    q.decisions.append(
        Decision(
            text="Решение: Закупить 2000₽ краски.",
            source_type="description",
            task_uuid=UUID_2,
            belongs_to="historical",
            recorded_date="10.01",
            kind=DecisionKind.HISTORICAL,
        )
    )
    q.decision_kind = DecisionKind.CONFLICTING
    doc, coverage = _doc(questions=[q])
    message = build_full_rich_message(doc, coverage=coverage, team_base=TEAM_BASE)
    text = visible_text(message)
    assert "Возможно, перенести полив на вечер." in text
    assert "Противоречивые свидетельства о решении" in text
    assert "Предыдущая запись (10.01): Решение: Закупить 2000₽ краски." in text


def test_single_common_warning_from_per_card_coverage_and_no_per_question_warning():
    doc_complete, cov_complete = _doc()
    msg_complete = build_full_rich_message(doc_complete, coverage=cov_complete, team_base=TEAM_BASE)
    assert "Внимание" not in visible_text(msg_complete)
    assert coverage_warning(cov_complete) is None

    doc_bad, cov_bad = _doc(coverage_complete=False)
    msg_bad = build_full_rich_message(doc_bad, coverage=cov_bad, team_base=TEAM_BASE)
    warning_nodes = [b for b in _all_nodes(msg_bad) if visible_text(b).startswith("Внимание")]
    assert len(warning_nodes) == 1
    assert visible_text(warning_nodes[0]) == COVERAGE_WARNING
    assert coverage_warning(cov_bad) == COVERAGE_WARNING
    # warning lives in the header, not inside any question's «Подробнее»
    for block in msg_bad["blocks"]:
        if block.get("type") == "details" and block["summary"] == "Подробнее":
            assert "Внимание" not in visible_text(block)
    rich_questions = visible_text(msg_bad).count("Полив газона")
    assert rich_questions >= 1


def test_coverage_warning_accepts_iterable_and_marks_any_error_incomplete():
    cards = [
        _coverage(UUID_1),
        _coverage(UUID_2, errors=["chat_pagination_incomplete"]),
    ]
    assert coverage_warning(cards) == COVERAGE_WARNING
    assert coverage_warning(None, source_incomplete=True) is not None
    assert coverage_warning([_coverage(UUID_1)]) is None


def test_digest_override_used_by_both_rich_and_strict_and_fallback_is_same():
    doc, coverage = _doc()
    digest = {"summary": "Краткий смысл: полив согласован на 1000₽.", "claims": []}
    rich_msg = build_full_rich_message(
        doc, digests={UUID_1: digest}, coverage=coverage, team_base=TEAM_BASE
    )
    rich_text = visible_text(rich_msg)
    assert "Краткий смысл: полив согласован на 1000₽." in rich_text
    assert "Решение: Выделить 1000₽ на полив газона." in rich_text

    strict = render_digest_strict_text(
        doc, digests={UUID_1: digest}, coverage=coverage, team_base=TEAM_BASE
    )
    assert "Краткий смысл: полив согласован на 1000₽." in strict
    assert "Решение: Выделить 1000₽ на полив газона." in strict

    # without a digest both renderers use the same deterministic extractive text
    rich_fallback = visible_text(
        build_full_rich_message(doc, coverage=coverage, team_base=TEAM_BASE)
    )
    strict_fallback = render_digest_strict_text(doc, coverage=coverage, team_base=TEAM_BASE)
    summary = "Полив газона — выделить 1000₽ на полив газона."
    assert summary in rich_fallback
    assert summary in strict_fallback
    assert "Краткий смысл" not in rich_fallback


def test_strict_text_mirrors_section5_rules():
    doc, coverage = _doc(coverage_complete=False)
    strict = render_digest_strict_text(doc, coverage=coverage, team_base=TEAM_BASE)
    lines = strict.splitlines()
    assert f"{TEAM_BASE}/#AAA-1" in strict
    assert "Решение: Выделить 1000₽ на полив газона." in strict
    assert "в работе · Иван" in strict
    assert "Подробнее:" in strict
    assert "10.04" in strict and "Кто | Сумма" in strict and "Иван | 1000₽" in strict
    assert UNCERTAIN_HEADING in strict
    assert DUTY_TITLE in strict
    assert sum(1 for line in lines if line.startswith("Внимание")) == 1
    assert COVERAGE_WARNING in strict
    assert "Категория вопроса не подтверждена" not in strict
    assert "Решение не зафиксировано" not in strict
    # no raw technical uuid leaks
    assert UUID_1 not in strict and UUID_2 not in strict


def test_rich_units_use_thin_divider_only_between_questions_and_repeat_title():
    doc, coverage = _doc()
    header, units, footer = build_rich_units(doc, coverage=coverage, team_base=TEAM_BASE)
    assert any(b.get("type") == "divider" for b in header)
    question_units = [
        u for u in units if u["blocks"] and visible_text(u["blocks"][0]).startswith("Полив газона")
    ]
    assert len(question_units) == 1
    dividers = [i for i, u in enumerate(units) if u["blocks"] == [{"type": "divider"}]]
    assert len(dividers) == 1
    # divider sits after the first question and before the next section heading
    q_index = units.index(question_units[0])
    assert q_index < dividers[0]
    assert visible_text(units[q_index + 1]["blocks"]) == ""
    assert "repeat" in question_units[0]
    assert visible_text(question_units[0]["repeat"]) == "Полив газона"
    assert all(u.get("section") is not None or u["blocks"] == [{"type": "divider"}] for u in units)


def test_pack_units_splitter_keeps_all_text_and_limits():
    questions = []
    for i in range(36):
        marker = f"МАРКЕР{i:02d}"
        long_text = ("Подробное описание полива и графика работ. " * 22) + marker
        card = _card(
            f"aaaaaaaa-aaaa-4aaa-8aaa-{i:012d}",
            f"SYN-{i}",
            f"Полив участка {i}",
            long_text,
        )
        questions.append(
            Question(
                card=card,
                section=Section.OLD_QUESTIONS,
                origin=QuestionOrigin.OLD,
                membership=Membership.CONFIRMED,
                disposition=Disposition.IN_PROGRESS,
                decisions=[
                    Decision(
                        text="Выделить 1000₽ на полив.",
                        source_type="description",
                        belongs_to="current",
                        kind=DecisionKind.CONFIRMED_CURRENT,
                    )
                ],
                decision_kind=DecisionKind.CONFIRMED_CURRENT,
                order_key=(i,),
            )
        )
    coverage = {
        q.card.task_uuid: _coverage(q.card.task_uuid) for q in questions
    }
    doc, _ = _doc(questions=questions)
    messages = build_rich_protocol(doc, coverage=coverage, team_base=TEAM_BASE)
    assert len(messages) >= 2
    for message in messages:
        assert not measure_message(message)["errors"]
    joined = "\n".join(visible_text(m) for m in messages)
    for i in range(36):
        assert f"МАРКЕР{i:02d}" in joined
        assert f"Полив участка {i}" in joined
    assert joined.count("Решение: Выделить 1000₽ на полив.") >= 36
    # continuation headers exist on subsequent messages
    assert "продолжение" in visible_text(messages[1])
    # no question text is silently truncated
    assert joined.count("Подробное описание полива и графика работ.") >= 36 * 10


def test_single_message_without_split_is_returned_as_one():
    doc, coverage = _doc()
    messages = build_rich_protocol(doc, coverage=coverage, team_base=TEAM_BASE)
    assert len(messages) == 1
    assert measure_message(messages[0])["errors"] == []


def test_integration_contract_question_blocks_and_digest_key():
    q = _q1()
    assert question_digest_key(q) == UUID_1
    evidence = question_evidence(q)
    assert evidence[0].id == "title"
    assert any("Выделить 1000₽ на полив газона." in r.text for r in evidence)
    blocks = question_blocks(
        title_node={"type": "bold", "text": "Полив газона"},
        summary="Полив газона согласован.",
        decision="Выделить 1000₽ на полив газона.",
        status="в работе · Иван",
        material_note=None,
        source_texts=["10.04 Решение: Выделить 1000₽ на полив газона."],
    )
    assert blocks[0]["type"] == "paragraph" and blocks[-1]["type"] == "details"


def test_title_without_approved_team_base_is_not_clickable_but_label_is_public():
    doc, coverage = _doc()
    message = build_full_rich_message(doc, coverage=coverage, team_base=None)
    assert _urls(message) == []
    text = visible_text(message)
    assert "Полив газона" in text and UUID_1 not in text
    strict = render_digest_strict_text(doc, coverage=coverage, team_base=None)
    assert UUID_1 not in strict and "Полив газона" in strict
