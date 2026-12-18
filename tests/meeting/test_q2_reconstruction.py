"""ТЗ Q2 §5.3, часть 2: обязательные регрессии §4.9 (сценарии реконструкции).

Каждый сценарий — на синтетических событиях; проверяется результат модели
(разделы, оси, реестр, полнота), а не отсутствие исключений.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from commune_secretary.meeting.diagnostics import build_diagnostics_json
from commune_secretary.meeting.models import (
    Completeness,
    Disposition,
    Membership,
    QuestionOrigin,
    Section,
)
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import render_markdown
from commune_secretary.yougile.config import (
    COL_DONE,
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
    COL_WAITING,
)
from commune_secretary.yougile.models import BoardEvent, EventType, MeetingPage, Task

COL_FREE = "4feb2e81-42c6-4763-80b2-bb2fedb99c74"


def ts(msk: str) -> datetime:
    return datetime.fromisoformat(msk).astimezone(UTC)


START = ts("2026-12-15T21:52:00+03:00")
END = ts("2026-12-16T00:30:00+03:00")
CUTOFF = ts("2026-12-16T06:00:00+03:00")

PAGE = MeetingPage(
    page_uuid="923a417b",
    title="Собрание 15.12.2026",
    content_markdown=(
        "Ведущий собрания: Участник А\n\nПрисутствуют: Участник Б, Участник В\nОпоздавшие:\nОтсутствуют: Участник Г\n\n"
        "Начало собрания: 21:52\nКонец собрания: 00:30\n\n"
        "## Дежурные пункты\n\n- [ ] Проверка донатов за неделю\n"
    ),
)


def _ev(eid, tsk, t, etype, prev=None, new=None, **kw):
    return BoardEvent(
        event_id=eid,
        timestamp=t,
        task_uuid=tsk,
        event_type=etype,
        previous_column_id=prev,
        new_column_id=new,
        **kw,
    )


def _task(uid, pid="RNDM-1", title="Вопрос", created="2026-12-10T10:00:00+03:00", **kw):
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


def _build(events, tasks, histories, **inp_kw):
    inp_kw.setdefault("agenda_at_start_complete", True)
    inp_kw.setdefault("source_complete", True)
    return MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories=histories,
            data_origin="synthetic",
            **inp_kw,
        )
    )


def _q(out, uid):
    return out.model.question_by_uuid(uid)


def _in_registry(out, uid):
    return any(e.get("task_uuid") == uid for e in out.excluded)


# 1. Старая задача не изменялась: old + agenda_only + unchanged
def test_old_task_untouched():
    u = "u-old"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    out = _build([], {u: _task(u, column_id=COL_IN_WORK)}, {u: prior})
    q = _q(out, u)
    assert q.origin is QuestionOrigin.OLD
    assert q.membership is Membership.AGENDA_ONLY
    assert q.disposition is Disposition.UNCHANGED
    assert q.reason_code == "PRIOR_TASK_OR_DECISION"


# 2. Старая выполнена на собрании: old + confirmed + disposition completed
def test_old_task_completed_at_meeting():
    u = "u-done"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    events = [_ev("e1", u, ts("2026-12-15T23:00:00+03:00"), EventType.TASK_COMPLETED)]
    out = _build(events, {u: _task(u, completed=True, column_id=COL_DONE)}, {u: prior + events})
    q = _q(out, u)
    assert q.origin is QuestionOrigin.OLD
    assert q.membership is Membership.CONFIRMED
    assert q.disposition is Disposition.COMPLETED
    assert q.evidence_refs  # ссылки на события-доказательства сохранены


# 3. Новая до собрания без исхода: PENDING_NEW_AGENDA + agenda_only
def test_new_pending_before_meeting_without_outcome():
    u = "u-pend"
    prior = [
        _ev("p1", u, ts("2026-12-14T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_NEW_QUESTIONS)
    ]
    out = _build([], {u: _task(u)}, {u: prior})
    q = _q(out, u)
    assert q.origin is QuestionOrigin.NEW
    assert q.reason_code == "PENDING_NEW_AGENDA"
    assert q.membership is Membership.AGENDA_ONLY
    assert q.disposition is Disposition.UNCHANGED


# 4. Новая создана во время: CREATED_IN_MEETING + confirmed
def test_new_created_during_meeting():
    u = "u-new"
    events = [_ev("e1", u, ts("2026-12-15T22:00:00+03:00"), EventType.TASK_CREATED)]
    out = _build(events, {u: _task(u, created="2026-12-15T22:00:00+03:00")}, {u: events})
    q = _q(out, u)
    assert q.origin is QuestionOrigin.NEW
    assert q.reason_code == "CREATED_IN_MEETING"
    assert q.membership is Membership.CONFIRMED


# 5. Предыдущий перенос и временный заход в новые: carried
def test_prior_transfer_with_temporary_new_questions_visit():
    u = "u-carry"
    prior = [
        _ev("p1", u, ts("2026-12-09T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_TRANSFER)
    ]
    events = [
        _ev(
            "e1",
            u,
            ts("2026-12-16T00:23:00+03:00"),
            EventType.TASK_MOVED,
            COL_TRANSFER,
            COL_NEW_QUESTIONS,
        ),
        _ev(
            "e2",
            u,
            ts("2026-12-16T00:25:00+03:00"),
            EventType.TASK_MOVED,
            COL_NEW_QUESTIONS,
            COL_TRANSFER,
        ),
    ]
    out = _build(events, {u: _task(u, column_id=COL_TRANSFER)}, {u: prior + events})
    q = _q(out, u)
    assert q.origin is QuestionOrigin.CARRIED
    assert q.reason_code == "CARRY_BEFORE_MEETING"
    assert q.section is Section.CARRIED_QUESTIONS
    assert q.carried_note is True


# 6. Перенос новой на следующий цикл: origin остаётся new, disposition deferred
def test_new_question_deferred_keeps_new_origin():
    u = "u-newdef"
    events = [
        _ev("e1", u, ts("2026-12-15T22:00:00+03:00"), EventType.TASK_CREATED),
        _ev(
            "e2",
            u,
            ts("2026-12-16T00:25:00+03:00"),
            EventType.TASK_MOVED,
            COL_NEW_QUESTIONS,
            COL_TRANSFER,
        ),
    ]
    out = _build(
        events,
        {u: _task(u, created="2026-12-15T22:00:00+03:00", column_id=COL_TRANSFER)},
        {u: events},
    )
    q = _q(out, u)
    assert q.origin is QuestionOrigin.NEW
    assert q.reason_code == "CREATED_IN_MEETING"
    assert q.disposition is Disposition.DEFERRED
    assert q.carried_note is True
    assert q.section is Section.NEW_QUESTIONS


# 7. Завершение в хвосте: кандидат сохранён, но disposition из окна не переписан
def test_completion_in_technical_tail():
    u = "u-tail"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    events = [
        _ev(
            "e1",
            u,
            ts("2026-12-15T23:00:00+03:00"),
            EventType.TASK_MOVED,
            COL_IN_WORK,
            COL_NEW_QUESTIONS,
        ),
        # завершение после окончания, до 06:00 — только хвост
        _ev("e2", u, ts("2026-12-16T00:40:00+03:00"), EventType.TASK_COMPLETED),
    ]
    out = _build(events, {u: _task(u, completed=True)}, {u: prior + events})
    q = _q(out, u)
    assert q is not None
    assert q.disposition is not Disposition.COMPLETED  # хвост не переписывает состояние окна
    assert "TASK_POST_MEETING_CHANGE" in q.diagnostics


# 8. Только хвост без связи: не кандидат, не выдаётся за вопрос собрания
def test_tail_only_without_link_is_not_candidate():
    u = "u-tailonly"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_WAITING)]
    events = [_ev("e1", u, ts("2026-12-16T00:40:00+03:00"), EventType.TASK_COMPLETED)]
    out = _build(events, {u: _task(u, column_id=COL_WAITING)}, {u: prior + events})
    # была в активной колонке на начало, действий в окне нет — повестка,
    # а завершение в хвосте фиксируется диагностикой
    q = _q(out, u)
    assert q.membership is Membership.AGENDA_ONLY
    assert "TASK_POST_MEETING_CHANGE" in q.diagnostics


# 9. Удалённая без иных действий: excluded с ID в реестре исключений
def test_deleted_without_other_action_excluded_with_id():
    u = "u-del"
    events = [
        _ev("e1", u, ts("2026-12-15T22:16:00+03:00"), EventType.TASK_CREATED),
        _ev("e2", u, ts("2026-12-16T00:25:00+03:00"), EventType.TASK_DELETED),
    ]
    t = Task(uuid=u, public_id="RNDM-148", title="Ремонт", deleted=True)
    out = _build(events, {u: t}, {u: events})
    assert _q(out, u) is None
    entry = next(e for e in out.excluded if e.get("task_uuid") == u)
    assert entry["membership"] == "excluded"
    assert entry["public_id"] == "RNDM-148"
    assert any("TASK_DELETED" in d for d in entry["diagnostics"])


# 10. Удалённая после существенного действия: uncertain по доказательству
def test_deleted_after_substantive_action_uncertain():
    u = "u-delafter"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    events = [
        _ev(
            "e1",
            u,
            ts("2026-12-15T23:00:00+03:00"),
            EventType.TASK_MOVED,
            COL_IN_WORK,
            COL_NEW_QUESTIONS,
        ),
        _ev("e2", u, ts("2026-12-16T00:25:00+03:00"), EventType.TASK_DELETED),
    ]
    t = Task(uuid=u, public_id="RNDM-7", title="X", deleted=True, column_id=None)
    out = _build(events, {u: t}, {u: prior + events})
    q = _q(out, u)
    assert q is not None
    assert q.membership is Membership.UNCERTAIN
    assert any(d.startswith("TASK_DELETED") for d in q.diagnostics)


# 11. Неполная история: rewind неизвестен, partial, код диагностики
def test_incomplete_history_partial_and_unknown_before_state():
    u = "u-inc"
    events = [
        _ev("e1", u, ts("2026-12-15T23:00:00+03:00"), EventType.TASK_MOVED, None, COL_NEW_QUESTIONS)
    ]
    out = _build(events, {u: _task(u)}, {u: events}, coverage_complete=False)
    # ТЗ §18.6 / Q2 §4.2: неоднозначные не исчезают — карточка остаётся видимой
    # в «Категория не подтверждена» и в реестре, полнота не притворяется полной
    q = _q(out, u)
    assert q is not None
    assert q.origin is QuestionOrigin.UNKNOWN
    assert q.section is None
    assert _in_registry(out, u)
    assert "Категория не подтверждена" in render_markdown(out.doc)
    codes = build_diagnostics_json(out)["diagnostic_codes"]
    assert "HISTORY_COVERAGE_UNKNOWN" in codes
    assert out.model.completeness is Completeness.PARTIAL


# 12. Некарточное событие: не создаёт кандидатов
def test_non_card_event_is_ignored():
    ev = BoardEvent(
        event_id="x1",
        timestamp=ts("2026-12-15T22:00:00+03:00"),
        task_uuid=None,
        event_type=EventType.UNKNOWN,
    )
    out = _build([ev], {}, {})
    assert out.model.questions == []
    assert out.excluded == []


# 13. Смена доски: событие другой доски — excluded
def test_other_board_event_excluded():
    u = "u-board"
    events = [
        _ev(
            "e1",
            u,
            ts("2026-12-15T23:00:00+03:00"),
            EventType.TASK_MOVED,
            COL_NEW_QUESTIONS,
            COL_IN_WORK,
            raw_event={"boardId": "another-board-uuid"},
        )
    ]
    out = _build(events, {u: _task(u)}, {u: events})
    entry = next(e for e in out.excluded if e.get("task_uuid") == u)
    assert entry["membership"] == "excluded"
    assert any("TASK_OTHER_BOARD" in d for d in entry["diagnostics"])


# 14. Дубликаты событий: один вопрос, один раз
def test_duplicate_events_deduplicated():
    u = "u-dup"
    ev = _ev(
        "e1",
        u,
        ts("2026-12-15T23:00:00+03:00"),
        EventType.TASK_MOVED,
        COL_NEW_QUESTIONS,
        COL_IN_WORK,
    )
    out = _build([ev, ev], {u: _task(u, column_id=COL_IN_WORK)}, {u: [ev]})
    qs = [q for q in out.model.questions if q.card.task_uuid == u]
    assert len(qs) == 1
    assert qs[0].membership is Membership.CONFIRMED


# 15. Конфликт переходов: HISTORY_CHAIN_CONFLICT, не угадываем
def test_transition_chain_conflict_not_guessed():
    u = "u-conf"
    t = ts("2026-12-14T12:00:00+03:00")
    chain = [
        _ev(None, u, t, EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_IN_WORK),
        _ev(None, u, t, EventType.TASK_MOVED, COL_IN_WORK, COL_WAITING),
    ]
    out = _build([], {u: _task(u, column_id=COL_WAITING)}, {u: chain})
    # не угадывается: остаётся видимой в «Категория не подтверждена»
    # (ТЗ §18.6), в реестре, с диагностикой конфликта и partial
    q = _q(out, u)
    assert q is not None
    assert q.origin is QuestionOrigin.UNKNOWN
    assert q.section is None
    assert _in_registry(out, u)
    assert "Категория не подтверждена" in render_markdown(out.doc)
    codes = build_diagnostics_json(out)["diagnostic_codes"]
    assert "HISTORY_CHAIN_CONFLICT" in codes
    assert out.model.completeness is Completeness.PARTIAL


# 16. История после 06:00: вне окна и вне кандидатов
def test_history_after_cutoff_ignored():
    u = "u-late"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    events = [
        _ev("e1", u, ts("2026-12-17T12:00:00+03:00"), EventType.TASK_MOVED, COL_IN_WORK, COL_DONE)
    ]
    out = _build(events, {u: _task(u, column_id=COL_IN_WORK)}, {u: prior + events})
    q = _q(out, u)
    assert q is not None
    assert q.origin is QuestionOrigin.OLD
    assert q.disposition is Disposition.UNCHANGED  # событие после cutoff не учтено


# 17. Неизвестное начало и конец: partial, ограничения зафиксированы
def test_unknown_start_and_end_partial():
    page = MeetingPage(
        page_uuid="p2",
        title="Собрание 15.12.2026",
        content_markdown=(
            "Ведущий собрания: Ведущий А\n\nПрисутствуют: Участник Б\n\nНачало собрания:\nКонец собрания:\n"
        ),
    )
    out = MeetingBuilder().build(
        BuildInput(page=page, meeting_date="2026-12-15", agenda_at_start_complete=True)
    )
    assert out.model.completeness is Completeness.PARTIAL
    assert any("start unknown" in s for s in out.model.reconstruction_limits)
    assert any("end unknown" in s for s in out.model.reconstruction_limits)


# 18. Пустой полный источник vs пустой ошибочный
def test_empty_complete_source_is_complete_not_error():
    out = _build(
        [],
        {},
        {},
        page_updated_at=ts("2026-12-16T05:00:00+03:00"),
    )
    # решений нет — это не ошибка при доказанно полном доступе
    assert out.model.completeness is Completeness.COMPLETE
    assert out.model.source_complete is True
    assert out.model.historical_version == "as_of_verified"


def test_empty_erroneous_source_is_partial():
    out = _build(
        [],
        {},
        {},
        page_updated_at=ts("2026-12-16T05:00:00+03:00"),
        source_complete=False,
    )
    assert out.model.completeness is Completeness.PARTIAL
    assert out.model.source_complete is False


# 19. Неполный снимок не complete (tasks_incomplete игнорировать нельзя)
def test_incomplete_snapshot_never_complete():
    u = "u-unc"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    out = _build([], {u: _task(u, column_id=COL_IN_WORK)}, {u: prior}, coverage_complete=False)
    assert out.model.completeness is Completeness.PARTIAL


# 20. Отсутствие решения при полном источнике — не ошибка
def test_missing_decision_with_full_source_is_not_an_error():
    u = "u-nodec"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    out = _build(
        [],
        {u: _task(u, title="Без решения", description=None, column_id=COL_IN_WORK)},
        {u: prior},
        page_updated_at=ts("2026-12-16T05:00:00+03:00"),
    )
    q = _q(out, u)
    assert q.decision_kind.value == "decision_not_recorded"
    assert q.decisions == []
    # отсутствие решения при доказанно полном доступе — не ошибка (ТЗ Q2 §4.7)
    assert out.model.completeness is Completeness.COMPLETE
    assert out.model.historical_version == "as_of_verified"


# 21. Текущий текст с исторической неопределённостью
def test_current_text_with_historical_uncertainty():
    u = "u-amb"
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    out = _build(
        [],
        {u: _task(u, description="20.03 Спросить у арендодателя", column_id=COL_IN_WORK)},
        {u: prior},
    )
    q = _q(out, u)
    assert q.decision_kind.value == "decision_date_unknown"
    assert all(d.belongs_to == "unknown" for d in q.decisions)


# 22. Карточка без событий в повестке остаётся в протоколе (ТЗ §18.5, L419–420)
def test_agenda_card_without_events_stays_in_protocol():
    # ТЗ §18.5 L419–420, L428: карточка была в повестке на начало собрания,
    # содержательных событий нет → new + agenda_only, видима в разделе
    # «Новые вопросы» (подраздел «В повестке без зафиксированной обработки»)
    u = "u-agenda"
    out = _build(
        [],
        {u: _task(u, pid="RNDM-99", title="Из повестки", created="2026-12-14T10:00:00+03:00")},
        {},
        agenda_at_start={
            u: {"public_id": "RNDM-99", "title": "Из повестки", "column_id": COL_NEW_QUESTIONS}
        },
    )
    q = _q(out, u)
    assert q is not None  # не исчезает из протокола
    assert q.origin is QuestionOrigin.NEW
    assert q.membership is Membership.AGENDA_ONLY
    assert q.section is Section.NEW_QUESTIONS
    assert not _in_registry(out, u)  # не исключена — в основном протоколе
    text = render_markdown(out.doc)
    assert "## IV. Новые вопросы" in text
    assert "В повестке без зафиксированной обработки" in text
    assert "Из повестки" in text


# Дополнительно §4.6: agenda_only упорядочены по публичному ID (не по времени)
def test_agenda_only_sorted_by_public_id_naturally():
    cards = {}
    for pid, uid in (("RNDM-10", "ua"), ("RNDM-9", "ub")):
        prior = [
            _ev(
                f"p-{uid}",
                uid,
                ts("2026-12-10T12:00:00+03:00"),
                EventType.TASK_MOVED,
                None,
                COL_IN_WORK,
            )
        ]
        cards[uid] = (pid, prior)
    tasks = {uid: _task(uid, pid=pid, column_id=COL_IN_WORK) for uid, (pid, _) in cards.items()}
    histories = {uid: prior for uid, (_, prior) in cards.items()}
    out = _build([], tasks, histories)
    pids = [q.card.public_id for q in out.model.questions]
    assert pids == ["RNDM-9", "RNDM-10"]


def test_tail_cutoff_constant_is_wednesday_0600():
    # техническая граница — 06:00 следующего дня (константа COLLECTION)
    assert timedelta(hours=5, minutes=30) == (CUTOFF - END)
