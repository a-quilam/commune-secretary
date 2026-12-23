"""Синтетические регрессии мандата 0.2.5 (раздел 3): семантика meeting-слоя.

Все идентификаторы, имена, суммы и даты — синтетические.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from commune_secretary.meeting.decisions import (
    DecisionKind,
    extract_from_description,
)
from commune_secretary.meeting.models import (
    Completeness,
    Disposition,
    Membership,
    QuestionOrigin,
    Section,
)
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.yougile.config import (
    COL_DISCUSSED,
    COL_DONE,
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
    COL_WAITING,
)
from commune_secretary.yougile.models import (
    BoardEvent,
    CardCoverage,
    EventType,
    MeetingPage,
    Task,
)


def ts(msk: str) -> datetime:
    return datetime.fromisoformat(msk).astimezone(UTC)


START = ts("2027-03-10T21:30:00+03:00")
END = ts("2027-03-11T00:40:00+03:00")
CUTOFF = ts("2027-03-11T06:00:00+03:00")

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
U3 = "33333333-3333-4333-8333-333333333333"
U4 = "44444444-4444-4444-8444-444444444444"
U5 = "55555555-5555-4555-8555-555555555555"

PAGE = MeetingPage(
    page_uuid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    title="Собрание 10.03.2027",
    content_markdown=(
        "Ведущий собрания: Мария\n\nПрисутствуют: Иван, Мария\n"
        "Отсутствуют:\n\nНачало собрания: 21:30\nКонец собрания: 00:40\n"
    ),
)


def _ev(eid, uid, t, etype, prev=None, new=None, **kw):
    return BoardEvent(
        event_id=eid,
        timestamp=t,
        task_uuid=uid,
        event_type=etype,
        previous_column_id=prev,
        new_column_id=new,
        **kw,
    )


def _task(uid, pid="SYN-1", title="Вопрос", created="2027-03-01T10:00:00+03:00", **kw):
    base = dict(
        uuid=uid,
        public_id=pid,
        title=title,
        column_id=COL_NEW_QUESTIONS,
        completed=False,
        created_at=ts(created),
    )
    base.update(kw)
    return Task(**base)


def _build(events, tasks, histories=None, **inp_kw):
    inp_kw.setdefault("agenda_at_start_complete", True)
    inp_kw.setdefault("source_complete", True)
    return MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2027-03-10",
            board_events=events,
            tasks=tasks,
            task_histories=histories or {},
            data_origin="synthetic",
            **inp_kw,
        )
    )


def _q(out, uid):
    return out.model.question_by_uuid(uid)


def test_morning_prep_and_new_to_wait_to_discussed_stays_new():
    # Утренняя подготовка (назначение/описание/название) не делает карточку старой.
    prep = [
        _ev("p1", U1, ts("2027-03-10T09:00:00+03:00"), EventType.TASK_ASSIGNEES_CHANGED),
        _ev("p2", U1, ts("2027-03-10T09:05:00+03:00"), EventType.TASK_DESCRIPTION_CHANGED),
        _ev("p3", U1, ts("2027-03-10T09:10:00+03:00"), EventType.TASK_RENAMED),
    ]
    during = [
        _ev(
            "m1", U1, ts("2027-03-10T21:40:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
        _ev(
            "m2", U1, ts("2027-03-10T22:10:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_DISCUSSED,
        ),
    ]
    out = _build(
        prep + during,
        {U1: _task(U1, column_id=COL_DISCUSSED)},
        {U1: prep + during},
    )
    q = _q(out, U1)
    assert q is not None
    assert q.origin is QuestionOrigin.NEW
    assert q.section is Section.NEW_QUESTIONS
    assert q.disposition is Disposition.DISCUSSED


def test_new_chain_to_work_discussed_and_transfer():
    events = [
        _ev(
            "a1", U1, ts("2027-03-10T21:45:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
        _ev(
            "a2", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_IN_WORK,
        ),
        _ev(
            "b1", U2, ts("2027-03-10T22:15:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_TRANSFER,
        ),
    ]
    out = _build(
        events,
        {
            U1: _task(U1, pid="SYN-2", column_id=COL_IN_WORK),
            U2: _task(U2, pid="SYN-3", column_id=COL_TRANSFER),
        },
        {U1: events[:2], U2: events[2:]},
    )
    q1 = _q(out, U1)
    q2 = _q(out, U2)
    assert q1.origin is QuestionOrigin.NEW and q1.disposition is Disposition.IN_PROGRESS
    # новый, перенесённый на следующее собрание, остаётся новым с исходом «перенесено»
    assert q2.origin is QuestionOrigin.NEW
    assert q2.disposition is Disposition.DEFERRED
    cc2 = next(c for c in out.classified if c.card.task_uuid == U2)
    assert cc2.transfer_registered is True


def test_created_after_midnight_is_new():
    events = [
        _ev(
            "n1", U1, ts("2027-03-11T00:10:00+03:00"),
            EventType.TASK_CREATED, None, COL_NEW_QUESTIONS,
        ),
        _ev(
            "n2", U1, ts("2027-03-11T00:20:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_DISCUSSED,
        ),
    ]
    out = _build(
        events,
        {U1: _task(U1, created="2027-03-11T00:10:00+03:00", column_id=COL_DISCUSSED)},
        {U1: events},
    )
    q = _q(out, U1)
    assert q.origin is QuestionOrigin.NEW
    assert q.section is Section.NEW_QUESTIONS


def test_old_from_waiting_and_in_work():
    hist1 = [
        _ev(
            "o1", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
    ]
    hist2 = [
        _ev(
            "o2", U2, ts("2027-03-08T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_IN_WORK,
        ),
    ]
    during = [
        _ev(
            "o3", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_DISCUSSED,
        ),
        _ev(
            "o4", U2, ts("2027-03-10T22:20:00+03:00"),
            EventType.TASK_MOVED, COL_IN_WORK, COL_DISCUSSED,
        ),
    ]
    out = _build(
        hist1 + hist2 + during,
        {
            U1: _task(U1, column_id=COL_DISCUSSED),
            U2: _task(U2, pid="SYN-2", column_id=COL_DISCUSSED),
        },
        {U1: hist1 + during[:1], U2: hist2 + during[1:]},
    )
    q1 = _q(out, U1)
    q2 = _q(out, U2)
    assert q1.origin is QuestionOrigin.OLD and q1.section is Section.OLD_QUESTIONS
    assert q2.origin is QuestionOrigin.OLD and q2.section is Section.OLD_QUESTIONS


def test_carried_from_previous_meeting_by_history():
    hist = [
        _ev(
            "c1", U1, ts("2027-03-09T20:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_TRANSFER,
        ),
    ]
    during = [
        _ev(
            "c2", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_TRANSFER, COL_DISCUSSED,
        ),
    ]
    out = _build(
        hist + during,
        {U1: _task(U1, created="2027-03-08T10:00:00+03:00", column_id=COL_DISCUSSED)},
        {U1: hist + during},
    )
    q = _q(out, U1)
    assert q.origin is QuestionOrigin.CARRIED
    assert q.section is Section.CARRIED_QUESTIONS
    assert q.disposition is Disposition.DISCUSSED


def test_restored_after_delete_has_no_eternal_deleted():
    hist = [
        _ev(
            "r1", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
    ]
    during = [
        _ev("r2", U1, ts("2027-03-10T22:00:00+03:00"), EventType.TASK_DELETED),
        _ev("r3", U1, ts("2027-03-10T22:02:00+03:00"), EventType.TASK_RESTORED),
        _ev(
            "r4", U1, ts("2027-03-10T22:10:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_DISCUSSED,
        ),
    ]
    out = _build(
        during,
        {U1: _task(U1, column_id=COL_DISCUSSED)},
        {U1: hist + during},
    )
    q = _q(out, U1)
    assert q is not None
    assert q.origin is QuestionOrigin.OLD
    assert not any("TASK_DELETED" in d for d in q.diagnostics)
    assert out.excluded == []


def test_message_event_does_not_create_second_card():
    events = [
        _ev(
            "msg1", U1, ts("2027-03-10T21:40:00+03:00"),
            EventType.TASK_COMMENT_ADDED,
            message_id=f"{U1}:1773170000000",
        ),
        _ev(
            "msg2", U1, ts("2027-03-10T21:41:00+03:00"),
            EventType.TASK_COMMENT_ADDED,
            message_id=f"{U1}:1773170060000",
        ),
        _ev(
            "mv1", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_DISCUSSED,
        ),
    ]
    out = _build(
        events,
        {U1: _task(U1, column_id=COL_DISCUSSED)},
        {U1: events},
    )
    assert sum(1 for q in out.model.questions if q.card.task_uuid == U1) == 1
    assert sum(1 for e in out.excluded if e.get("task_uuid") == U1) == 0


def test_closed_open_in_work_final_in_progress():
    hist = [
        _ev(
            "w1", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
    ]
    during = [
        _ev("w2", U1, ts("2027-03-10T21:50:00+03:00"), EventType.TASK_COMPLETED),
        _ev("w3", U1, ts("2027-03-10T21:55:00+03:00"), EventType.TASK_UNCOMPLETED),
        _ev(
            "w4", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_IN_WORK,
        ),
    ]
    out = _build(
        during,
        {U1: _task(U1, column_id=COL_IN_WORK, completed=False)},
        {U1: hist + during},
    )
    q = _q(out, U1)
    assert q.disposition is Disposition.IN_PROGRESS


def test_discussed_vs_done_conflict_records_both():
    hist = [
        _ev(
            "d1", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
    ]
    during = [
        _ev(
            "d2", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_DISCUSSED,
        ),
    ]
    out = _build(
        during,
        {U1: _task(U1, column_id=COL_DISCUSSED, completed=True)},
        {U1: hist + during},
    )
    q = _q(out, U1)
    assert q.disposition is Disposition.DISCUSSED
    conflict = [d for d in q.diagnostics if d.startswith("TASK_STATE_CONFLICT")]
    assert conflict
    assert any("completed flag=true" in d for d in conflict)
    assert any("Обсуждено ≠ Готово" in d for d in conflict)


def test_post_meeting_column_change_does_not_rewrite_outcome():
    hist = [
        _ev(
            "p1", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
    ]
    during = [
        _ev(
            "p2", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_DISCUSSED,
        ),
    ]
    after = [
        _ev(
            "p3", U1, ts("2027-03-11T01:30:00+03:00"),
            EventType.TASK_MOVED, COL_DISCUSSED, COL_DONE,
        ),
    ]
    out = _build(
        during + after,
        {U1: _task(U1, column_id=COL_DONE)},
        {U1: hist + during + after},
    )
    q = _q(out, U1)
    assert q.disposition is Disposition.DISCUSSED
    assert "TASK_POST_MEETING_CHANGE" in q.diagnostics


def test_rename_series_is_registered_change_not_confirmed_decision():
    hist = [
        _ev(
            "s1", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_WAITING,
        ),
    ]
    during = [
        _ev("s2", U1, ts("2027-03-10T21:50:00+03:00"), EventType.TASK_RENAMED),
        _ev("s3", U1, ts("2027-03-10T21:51:00+03:00"), EventType.TASK_RENAMED),
    ]
    out = _build(
        during,
        {
            U1: _task(
                U1,
                title="Обсудить установку ограждения",
                description="Нужно обсудить установку ограждения у входа.",
                column_id=COL_WAITING,
            )
        },
        {U1: hist + during},
    )
    q = _q(out, U1)
    cc = next(c for c in out.classified if c.card.task_uuid == U1)
    assert cc.change_registered is True
    assert q.membership is not Membership.CONFIRMED
    assert any("TASK_RENAMED_REGISTERED" in d for d in q.diagnostics)
    assert q.decision_kind is not DecisionKind.CONFIRMED_CURRENT


def test_equal_timestamp_move_chain_with_ids_resolves():
    hist = [
        _ev(
            "q1", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_IN_WORK,
        ),
        _ev(
            "q2", U1, ts("2027-03-09T12:00:00+03:00"),
            EventType.TASK_MOVED, COL_IN_WORK, COL_WAITING,
        ),
    ]
    during = [
        _ev(
            "q3", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_DISCUSSED,
        ),
    ]
    out = _build(
        during,
        {U1: _task(U1, column_id=COL_DISCUSSED)},
        {U1: hist + during},
    )
    q = _q(out, U1)
    cc = next(c for c in out.classified if c.card.task_uuid == U1)
    assert q.origin is QuestionOrigin.OLD
    assert not any("HISTORY_CHAIN_CONFLICT" in n for n in cc.timeline.reconstruction_notes)


def test_per_card_coverage_error_does_not_block_others_and_empty_is_partial():
    cov_bad = CardCoverage(
        card_uuid=U1,
        card_fetched=False,
        history_fetched=False,
        interval_covered=False,
        description_available=False,
        chat_available=False,
        header_version_available=False,
        errors=["card_unavailable"],
    )
    cov_ok = CardCoverage(
        card_uuid=U2,
        card_fetched=True,
        history_fetched=True,
        interval_covered=True,
        description_available=True,
        chat_available=True,
        header_version_available=False,
        errors=[],
    )
    events = [
        _ev(
            "c2", U2, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_DISCUSSED,
        ),
    ]
    out = _build(
        events,
        {
            U1: _task(U1, pid="SYN-4"),
            U2: _task(U2, pid="SYN-5", column_id=COL_DISCUSSED),
        },
        {U2: events},
        card_coverage={U1: cov_bad, U2: cov_ok},
    )
    assert _q(out, U2) is not None
    assert out.completeness is Completeness.PARTIAL
    assert "card_unavailable" in out.diagnostics.codes()
    assert any("card_unavailable" in d for d in _q(out, U1).diagnostics)

    # пустой ответ карточки не считается успешной полной выборкой
    cov_empty = CardCoverage(
        card_uuid=U2,
        card_fetched=False,
        history_fetched=False,
        interval_covered=False,
        description_available=False,
        chat_available=False,
        header_version_available=False,
        errors=["history_empty_response"],
    )
    out2 = _build(
        events,
        {U2: _task(U2, pid="SYN-5", column_id=COL_DISCUSSED)},
        {U2: events},
        card_coverage={U2: cov_empty},
    )
    assert out2.completeness is Completeness.PARTIAL


def test_html_decisions_markers_tables_and_tentative():
    def extract(desc, **kw):
        kw.setdefault("created_during_meeting", True)
        return extract_from_description(
            desc,
            meeting_date=date(2027, 3, 10),
            task_uuid=U1,
            task_public_id="SYN-1",
            historical_version_available=None,
            **kw,
        )

    # <p><strong>Решение:</strong>… + таблица сохраняется целиком
    html = (
        "<p><strong>Решение:</strong> Утвердить бюджет 4321 ₽</p>"
        "<p>Итог: закупить материалы</p>"
        "<p>Не запостим спорный пункт</p>"
        "<table><tr><td>Иван</td><td>4321</td></tr>"
        "<tr><td>Мария</td><td>1200</td></tr></table>"
    )
    ex = extract(html)
    assert ex.decisions
    joined = "\n".join(d.text for d in ex.decisions)
    assert "Решение:" in joined and "Утвердить бюджет 4321" in joined
    assert "Итог: закупить материалы" in joined
    assert "Не запостим спорный пункт" in joined
    assert "Иван" in joined and "Мария" in joined and "1200" in joined
    assert ex.kind is DecisionKind.CANDIDATE_CURRENT

    # bold внутри абзаца
    ex_bold = extract("<p>Обсудили и <strong>Решили:</strong> принять смету 1200 ₽</p>")
    assert any("принять смету 1200" in d.text for d in ex_bold.decisions)

    # короткая запись без маркеров
    ex_short = extract("10.03 Принять смету 1200 ₽")
    assert ex_short.decisions
    assert ex_short.kind is DecisionKind.CONFIRMED_CURRENT

    # датированная постановка вопроса и повествовательная заметка — не решения
    assert extract("10.03 Что делать с ограждением?").kind is DecisionKind.NOT_RECORDED
    assert extract("10.03 Иван уточнил детали по ограждению").kind is DecisionKind.NOT_RECORDED

    # условность/предложение не утверждается
    ex_tent = extract("<p><strong>Решение:</strong> предлагается вроде бы принять смету</p>")
    assert ex_tent.decisions
    assert ex_tent.kind is DecisionKind.CANDIDATE_CURRENT
    assert all(d.kind is not DecisionKind.CONFIRMED_CURRENT for d in ex_tent.decisions)


def test_decision_overnight_and_history_signal_not_proof():
    # датированный блок после полуночи может принадлежать собранию предыдущего дня
    ex = extract_from_description(
        "11.03 Решили принять смету 1200 ₽",
        meeting_date=date(2027, 3, 10),
        task_uuid=U1,
        task_public_id="SYN-1",
        created_during_meeting=True,
        historical_version_available=None,
        meeting_end_date=date(2027, 3, 11),
    )
    assert ex.decisions
    assert ex.decisions[0].belongs_to == "current"

    # наличие события правки не доказывает текст на cutoff: в протоколе
    # hist_available не передаётся как True, запись остаётся кандидатом
    hist = [
        _ev(
            "h1", U1, ts("2027-03-10T22:00:00+03:00"),
            EventType.TASK_DESCRIPTION_CHANGED,
        ),
        _ev(
            "h2", U1, ts("2027-03-10T22:05:00+03:00"),
            EventType.TASK_MOVED, COL_WAITING, COL_DISCUSSED,
        ),
    ]
    out = _build(
        hist,
        {
            U1: _task(
                U1,
                description="**Решение:** принять смету 1200 ₽",
                column_id=COL_DISCUSSED,
            )
        },
        {U1: hist},
    )
    q = _q(out, U1)
    assert q.decision_kind is not DecisionKind.CONFIRMED_CURRENT
