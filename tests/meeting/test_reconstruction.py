"""Тесты реконструкции и классификации: сценарии ТЗ §23 (RNDM-*), §31.5–31.6.

Синтетические фикстуры воспроизводят документированные факты собрания
15.12.2026 (ТЗ §23): временный заход RNDM-66 в «Новые вопросы», перенос
RNDM-138, создание+удаление RNDM-148/150, карточка-кандидат RNDM-149,
массовый перенос семи карточек.
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.meeting.models import Membership, QuestionOrigin, Section
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.yougile.config import COL_DONE, COL_NEW_QUESTIONS, COL_TRANSFER
from commune_secretary.yougile.models import BoardEvent, EventType, MeetingPage, Task

SA = "067b1910-403f-481f-84a5-2bcc1438ca4d"
COL_IN_WORK = "cb5d65c1-725f-4729-b46e-9103ae074e20"
COL_WAITING = "f8100c1d-fb77-4224-aaab-17b56c3a3dc0"


def ts(msk: str) -> datetime:
    return datetime.fromisoformat(msk).astimezone(UTC)


PAGE = MeetingPage(
    page_uuid="923a417b",
    title="Собрание 15.12.2026",
    content_markdown=(
        "Ведущий собрания: Илья\n\nПрисутствуют: Влад, Яся\nОпоздавшие:\nОтсутствуют: Аля\n\n"
        "Начало собрания: 21:52\nКонец собрания: 00:30\n\n"
        "## Дежурные пункты\n\n- [ ] Проверка донатов за неделю\n"
    ),
)

MEETING_START = ts("2026-12-15T21:52:00+03:00")
MEETING_END = ts("2026-12-16T00:30:00+03:00")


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


def _base_builder(events, tasks, histories):
    return MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories=histories,
            data_origin="reconstructed_fixture",
        )
    )


def test_rndm66_temporary_visit_to_new_questions_is_carried():
    """ТЗ §23.1: RNDM-66 — перенос→новые→перенос; не новая; решение 24.11 историческое."""
    u = "u66"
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
    # предшествующая история: перенос в прошлом собрании
    prior = [
        _ev(
            "p1",
            u,
            ts("2026-12-09T12:00:00+03:00"),
            EventType.TASK_MOVED,
            COL_NEW_QUESTIONS,
            COL_TRANSFER,
        ),
    ]
    t = Task(
        uuid=u,
        public_id="RNDM-66",
        title="Цели Рандома, куда мы движемся?",
        description="24.11 Леша спросит у всех и сделает сводку",
        column_id=COL_TRANSFER,
        completed=False,
        created_at=ts("2026-11-12T10:00:00+03:00"),
    )
    out = _base_builder(events, {u: t}, {u: prior + events})
    q = out.model.question_by_uuid(u)
    assert q is not None
    assert q.section is Section.CARRIED_QUESTIONS
    assert q.origin is QuestionOrigin.CARRIED
    assert q.carried_note is True
    # решение 24.11 — не новое решение 15.12
    assert all(d.belongs_to == "historical" for d in q.decisions)
    assert q.decision_kind.value == "historical_decision"
    # одна карточка — один вопрос (не два из-за двух перемещений)
    assert [x.card.task_uuid for x in out.model.questions].count(u) == 1


def test_rndm138_question_description_is_not_decision():
    """ТЗ §23.2: описание исходного вопроса не становится решением."""
    u = "u138"
    events = [
        _ev(
            "e1",
            u,
            ts("2026-12-16T00:25:00+03:00"),
            EventType.TASK_MOVED,
            COL_NEW_QUESTIONS,
            COL_TRANSFER,
        ),
    ]
    t = Task(
        uuid=u,
        public_id="RNDM-138",
        title="Обсудить сообщение о воровстве",
        description="Кто-то что-то украл — нужно обсудить на собрании.",
        column_id=COL_TRANSFER,
        completed=False,
        created_at=ts("2026-12-08T10:00:00+03:00"),
    )
    out = _base_builder(events, {u: t}, {u: events})
    q = out.model.question_by_uuid(u)
    assert q.decision_kind.value == "decision_not_recorded"
    assert q.decisions == [] or all(d.belongs_to != "current" for d in q.decisions)


def test_rndm148_created_and_deleted_stays_diagnostic():
    """ТЗ §23.3: создана и удалена — не полноценный вопрос, не отмена, без решения."""
    u = "u148"
    events = [
        _ev("e1", u, ts("2026-12-15T22:16:00+03:00"), EventType.TASK_CREATED),
        _ev("e2", u, ts("2026-12-16T00:25:00+03:00"), EventType.TASK_DELETED),
    ]
    t = Task(
        uuid=u, public_id="RNDM-148", title="Ремонт", deleted=True, column_id=None, completed=None
    )
    out = _base_builder(events, {u: t}, {u: events})
    # карточка не в основном протоколе как полноценный вопрос с решением
    q = out.model.question_by_uuid(u)
    if q is not None:
        assert q.decision_kind.value in ("decision_not_recorded", "decision_source_unavailable")
        assert q.decisions == []
    # но она не исчезла из исследования
    all_uuids = [x.card.task_uuid for x in out.model.questions] + [
        e.get("task_uuid") for e in out.excluded
    ]
    assert u in all_uuids


def test_rndm149_undated_description_is_candidate():
    """ТЗ §23.4: RNDM-149 — кандидат новых вопросов, текст дословно, не «Вопрос решён»."""
    u = "u149"
    events = [
        _ev("e1", u, ts("2026-12-16T00:21:00+03:00"), EventType.TASK_CREATED),
        _ev(
            "e2",
            u,
            ts("2026-12-16T00:25:00+03:00"),
            EventType.TASK_MOVED,
            COL_NEW_QUESTIONS,
            COL_DONE,
        ),
        _ev("e3", u, ts("2026-12-16T00:27:00+03:00"), EventType.TASK_COMPLETED),
    ]
    t = Task(
        uuid=u,
        public_id="RNDM-149",
        title="Бан марины:(",
        description="Забанили. Илья напишет.",
        column_id=COL_DONE,
        completed=True,
        created_at=ts("2026-12-16T00:21:00+03:00"),
    )
    out = _base_builder(events, {u: t}, {u: events})
    q = out.model.question_by_uuid(u)
    assert q.section is Section.NEW_QUESTIONS
    assert q.decision_kind.value in ("candidate_current_decision", "decision_date_unknown")
    # фактический текст сохранён, формулировка не заменена
    assert any(d.text == "Забанили. Илья напишет." for d in q.decisions)
    # «Готово» не превращено в текст решения
    assert not any(d.text == "Вопрос решён" for d in q.decisions)


def test_rndm150_created_deleted_short_interval():
    """ТЗ §23.5: не полноценный вопрос; сохраняется в диагностике; без слияния."""
    u = "u150"
    events = [
        _ev("e1", u, ts("2026-12-16T00:20:00+03:00"), EventType.TASK_CREATED),
        _ev("e2", u, ts("2026-12-16T00:22:00+03:00"), EventType.TASK_DELETED),
    ]
    t = Task(uuid=u, public_id="RNDM-150", title="Черновик", deleted=True)
    other = Task(uuid="u144", public_id="RNDM-144", title="Черновик", column_id=COL_TRANSFER)
    out = _base_builder(events, {u: t, "u144": other}, {u: events})
    assert not any(q.card.task_uuid == u for q in out.model.questions)
    assert any(e.get("task_uuid") == u for e in out.excluded)


def test_mass_transfer_not_duplicated_not_chronology():
    """ТЗ §23.6: массовый перенос — не порядок разговора; карточки не дублируются."""
    uuids = ["u66", "u138", "u139", "u140", "u142", "u143", "u144"]
    events = []
    tasks = {}
    histories = {}
    for i, u in enumerate(uuids):
        t = ts(f"2026-12-16T00:2{i}:00+03:00")
        events.append(_ev(f"e-{u}", u, t, EventType.TASK_MOVED, COL_NEW_QUESTIONS, COL_TRANSFER))
        tasks[u] = Task(
            uuid=u,
            public_id=f"RNDM-{u[-3:]}",
            title=f"Вопрос {u}",
            column_id=COL_TRANSFER,
            created_at=ts("2026-12-10T00:00:00+03:00"),
        )
        histories[u] = [events[-1]]
    out = _base_builder(events, tasks, histories)
    ids = [q.card.task_uuid for q in out.model.questions]
    assert len(ids) == len(set(ids))


def test_old_question_without_events_is_agenda_only():
    """ТЗ §17.3/§18.1: старая карточка без изменений — повестка, не «Обсудили»."""
    u = "u-old"
    prior = [
        _ev(
            "p1",
            u,
            ts("2026-12-10T12:00:00+03:00"),
            EventType.TASK_MOVED,
            COL_NEW_QUESTIONS,
            COL_IN_WORK,
        )
    ]
    t = Task(
        uuid=u,
        public_id="RNDM-40",
        title="Старая задача",
        column_id=COL_IN_WORK,
        completed=False,
        created_at=ts("2026-12-01T10:00:00+03:00"),
    )
    out = _base_builder([], {u: t}, {u: prior})
    q = out.model.question_by_uuid(u)
    assert q.membership is Membership.AGENDA_ONLY
    assert q.decision_kind.value == "decision_not_recorded"


def test_repeated_transfer_preserves_carried_origin():
    """ТЗ §18.2: перенос→новые→снова перенос не делает вопрос новым."""
    u = "u-carry"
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
    prior = [
        _ev("p1", u, ts("2026-12-09T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_TRANSFER)
    ]
    t = Task(
        uuid=u,
        public_id="RNDM-66",
        title="Переносный вопрос",
        column_id=COL_TRANSFER,
        created_at=ts("2026-11-20T10:00:00+03:00"),
    )
    out = _base_builder(events, {u: t}, {u: prior + events})
    q = out.model.question_by_uuid(u)
    assert q.origin is QuestionOrigin.CARRIED and q.section is Section.CARRIED_QUESTIONS


def test_end_column_change_does_not_rewrite_origin():
    """ТЗ §16.4/§18.5: конечная колонка не задним числом меняет классификацию."""
    u = "u-moved-later"
    # до собрания — «В работе» (старый вопрос); после собрания — «Готово»
    prior = [_ev("p1", u, ts("2026-12-10T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_IN_WORK)]
    post = [
        _ev("p2", u, ts("2026-12-16T10:00:00+03:00"), EventType.TASK_MOVED, COL_IN_WORK, COL_DONE)
    ]
    t = Task(
        uuid=u,
        public_id="RNDM-88",
        title="Задача",
        column_id=COL_DONE,
        completed=True,
        created_at=ts("2026-12-01T10:00:00+03:00"),
    )
    out = _base_builder([], {u: t}, {u: prior + post})
    q = out.model.question_by_uuid(u)
    assert q.origin is QuestionOrigin.OLD


def test_no_duplicate_sections_for_one_uuid():
    """Инвариант 1 (ТЗ §31.12): UUID не в нескольких разделах."""
    u = "u-multi"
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
    prior = [
        _ev("p1", u, ts("2026-12-09T12:00:00+03:00"), EventType.TASK_MOVED, None, COL_TRANSFER)
    ]
    t = Task(
        uuid=u,
        public_id="RNDM-66",
        title="X",
        column_id=COL_TRANSFER,
        created_at=ts("2026-11-12T00:00:00+03:00"),
    )
    out = _base_builder(events, {u: t}, {u: prior + events})
    sections = [q.section for q in out.model.questions if q.card.task_uuid == u]
    assert len(sections) <= 1


def test_order_stable_between_reruns():
    """Инвариант 7: повторный запуск на одном снимке — идентичный порядок."""
    events = [
        _ev("e1", "ua", ts("2026-12-16T00:21:00+03:00"), EventType.TASK_CREATED),
        _ev("e2", "ub", ts("2026-12-16T00:22:00+03:00"), EventType.TASK_CREATED),
    ]
    tasks = {
        "ua": Task(
            uuid="ua",
            public_id="RNDM-21",
            title="A",
            column_id=COL_NEW_QUESTIONS,
            created_at=ts("2026-12-16T00:21:00+03:00"),
        ),
        "ub": Task(
            uuid="ub",
            public_id="RNDM-22",
            title="B",
            column_id=COL_NEW_QUESTIONS,
            created_at=ts("2026-12-16T00:22:00+03:00"),
        ),
    }
    histories = {"ua": [events[0]], "ub": [events[1]]}
    out1 = _base_builder(events, tasks, histories)
    out2 = _base_builder(list(reversed(events)), tasks, histories)
    assert [q.card.task_uuid for q in out1.model.questions] == [
        q.card.task_uuid for q in out2.model.questions
    ]
