"""Регрессии зоны C (ревизия Codex №7, №8, №9).

Все идентификаторы, названия и даты — синтетические.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from commune_secretary.meeting.decisions import (
    INLINE_DECISION_MARKER_RE,
    DecisionKind,
    extract_from_description,
)
from commune_secretary.meeting.models import Completeness, QuestionOrigin
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.timeline import rewind_field
from commune_secretary.yougile.config import (
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
)
from commune_secretary.yougile.models import (
    BoardEvent,
    CardCoverage,
    EventType,
    MeetingPage,
    Task,
)

U1 = "a1111111-1111-4111-8111-111111111111"
U2 = "b2222222-2222-4222-8222-222222222222"

PAGE = MeetingPage(
    page_uuid="c3333333-3333-4333-8333-333333333333",
    title="Собрание 10.03.2027",
    content_markdown=(
        "Ведущий собрания: Синтетик\n\n"
        "Присутствуют: Синтетик\n"
        "Отсутствуют:\n\n"
        "Начало собрания: 21:30\nКонец собрания: 00:40\n"
    ),
)


def ts(msk: str) -> datetime:
    return datetime.fromisoformat(msk).astimezone(UTC)


def _task(uid: str, pid: str) -> Task:
    return Task(
        uuid=uid,
        public_id=pid,
        title="Синтетический вопрос",
        column_id=COL_NEW_QUESTIONS,
        completed=False,
        created_at=ts("2027-03-01T10:00:00+03:00"),
    )


def _coverage(uid: str, **kw) -> CardCoverage:
    base = dict(
        card_uuid=uid,
        card_fetched=True,
        history_fetched=True,
        interval_covered=True,
        description_available=True,
        chat_available=False,
        header_version_available=False,
        errors=["chat_unavailable"],
    )
    base.update(kw)
    return CardCoverage(**base)


# ==== №9: вопрос-параграф с маркером решения — не подтверждённое решение ====


def test_question_paragraph_with_decision_marker_is_not_confirmed_decision():
    probe = "22.12 Когда приняли бюджет?"
    # живая проба: слово-маркер «приняли» без пунктуации матчится в вопросе
    assert INLINE_DECISION_MARKER_RE.search(probe) is not None

    out = extract_from_description(
        probe,
        meeting_date=date(2026, 12, 15),
        task_uuid=U1,
        task_public_id="SYN-9",
        created_during_meeting=True,
        historical_version_available=True,
        changed_in_window=True,
    )
    assert out.kind is not DecisionKind.CONFIRMED_CURRENT
    assert out.decisions == []


# ==== №8: создание после cut проверяется до after-move ====


def test_created_after_cut_then_moved_is_object_not_existing_at_cut():
    created = BoardEvent(
        event_id="c1",
        timestamp=ts("2026-12-15T21:55:00+03:00"),
        task_uuid=U1,
        event_type=EventType.TASK_CREATED,
        new_column_id=COL_NEW_QUESTIONS,
    )
    moved = BoardEvent(
        event_id="m1",
        timestamp=ts("2026-12-15T22:10:00+03:00"),
        task_uuid=U1,
        event_type=EventType.TASK_MOVED,
        previous_column_id=COL_NEW_QUESTIONS,
        new_column_id=COL_IN_WORK,
    )
    hv = rewind_field(
        COL_IN_WORK,
        [created, moved],
        ts("2026-12-15T21:52:00+03:00"),
    )
    assert hv.value is None
    assert hv.proven is True
    assert hv.reason == "OBJECT_NOT_EXISTING_AT_CUT"


# ==== №7: chat_unavailable не обнуляет историю перемещений ====


def test_chat_unavailable_keeps_prior_disposition_false_for_full_movements():
    events: list[BoardEvent] = []
    tasks = {U1: _task(U1, "SYN-7")}
    histories = {U1: []}

    # Контроль: полная история перемещений + ошибка чтения чата.
    out = MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2027-03-10",
            board_events=events,
            tasks=tasks,
            task_histories=histories,
            card_coverage={U1: _coverage(U1)},
            source_complete=True,
            agenda_at_start_complete=True,
            data_origin="synthetic",
        )
    )
    q = out.model.question_by_uuid(U1)
    assert q is not None
    assert q.origin is QuestionOrigin.NEW
    assert q.reason_code == "PENDING_NEW_AGENDA"
    # чат действительно недоступен → документ честно неполный
    assert out.completeness is Completeness.PARTIAL
    cc = next(c for c in out.classified if c.card.task_uuid == U1)
    assert not any(
        "TASK_HISTORY_INCOMPLETE" in note for note in cc.timeline.reconstruction_notes
    )

    # Негативный контроль: неполнота именно task-events по-прежнему
    # не доказывает отсутствие предыстории.
    out_bad = MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2027-03-10",
            board_events=events,
            tasks=tasks,
            task_histories=histories,
            card_coverage={
                U1: _coverage(
                    U1,
                    history_fetched=False,
                    errors=["history_unavailable"],
                )
            },
            source_complete=True,
            agenda_at_start_complete=True,
            data_origin="synthetic",
        )
    )
    q_bad = out_bad.model.question_by_uuid(U1)
    assert q_bad is not None
    assert q_bad.origin is QuestionOrigin.UNKNOWN
    assert q_bad.reason_code == "ORIGIN_NOT_PROVEN"
