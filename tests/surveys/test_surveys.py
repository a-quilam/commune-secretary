"""Тесты отбора задач и сопоставления исполнителей (ТЗ §31.9–31.10)."""

from __future__ import annotations

from commune_secretary.surveys.identity import IdentityResolver, split_assignees
from commune_secretary.surveys.models import AnswerState, PersonRef, RecipientStatus, Response
from commune_secretary.surveys.planning import SurveyPlanner
from commune_secretary.surveys.summary import SummaryBuilder, render_summary_text
from commune_secretary.yougile.config import (
    COL_DISCUSSED,
    COL_FREE_TASKS,
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
    COL_WAITING,
)
from commune_secretary.yougile.models import Task

SA = "067b1910-403f-481f-84a5-2bcc1438ca4d"
PR = "40856c96-3262-4eb5-9c52-541c10be7c57"


class M:
    def __init__(self, tid, dn, state="active", names=(), can_dm=True):
        self.tg_user_id = tid
        self.display_name = dn
        self.membership_state = state
        self.all_names = list(names)
        # Q6 §4.2: legacy-реестр тестов описывает допущенных участников
        # с доступным DM; недопуск задаётся state (pending/archived)
        self.can_dm = can_dm


ROSTER = [
    M(111, "Илья", names=["Лёша", "Алексей"]),  # варианты имени Ильи (§26.3)
    M(222, "Гоша"),
    M(333, "Яся"),
    M(444, "Влад"),
    M(555, "Аля", "pending"),
    M(666, "Архивный", "archived"),
]


def _t(uuid, col, **kw):
    kw.setdefault("completed", False)
    kw.setdefault("archived", False)  # полные факты отбора (Q5 §A): None -> uncertain
    return Task(uuid=uuid, column_id=col, **kw)


def test_polled_columns_in_work_waiting():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_IN_WORK, title="a", stickers={SA: "Илья"}),
        _t("u2", COL_WAITING, title="b", stickers={SA: "Яся"}),
    ]
    plan, sel = pl.build_plan(tasks, cycle_id="c")
    assert {i.task_uuid for i in plan.items} == {"u1", "u2"}


def test_polled_column_without_assignee_goes_to_excluded():
    """Карточка отбирается, но без исполнителя не имеет получателя (ТЗ §25.3 п.6,
    Q5 §E: один SurveyPlanItem на каждое отобранное поручение, даже без готового
    адресата): не исключается молча — item без delivery_eligible + запись
    «требует внимания» в unmapped_report."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="a")]
    plan, sel = pl.build_plan(tasks, cycle_id="c")
    assert sel.selected and len(plan.items) == 1
    assert not any(a.delivery_eligible for a in plan.items[0].assignments)
    assert plan.unmapped_report and plan.unmapped_report[0]["task_uuid"] == "u1"


def test_free_task_requires_assignee():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    with_a = _t("u1", COL_FREE_TASKS, title="a", stickers={SA: "Яся"})
    without = _t("u2", COL_FREE_TASKS, title="b")
    plan, _ = pl.build_plan([with_a, without], cycle_id="c")
    assert {i.task_uuid for i in plan.items} == {"u1"}


def test_transfer_newq_discussed_not_polled_with_diag():
    """Q5 §A: карточки непопулярных колонок исключаются с нормативными кодами;
    явные исполнители там дают ASSIGNED_IN_EXCLUDED_COLUMN (диагностика §25.1)."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_TRANSFER, title="p", stickers={SA: "Влад"}),
        _t("u2", COL_NEW_QUESTIONS, title="n"),
        _t("u3", COL_DISCUSSED, title="d", stickers={SA: "Илья"}),
    ]
    plan, sel = pl.build_plan(tasks, cycle_id="c")
    assert plan.items == []
    reasons = [e["reason"] for e in plan.excluded]
    assert reasons.count("ASSIGNED_IN_EXCLUDED_COLUMN") == 2
    assert reasons.count("EXCLUDED_COLUMN") == 1


def test_completed_and_archived_excluded():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_IN_WORK, title="a", completed=True),
        _t("u2", COL_IN_WORK, title="b", archived=True),
    ]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    assert plan.items == []


def test_name_in_description_does_not_make_assignee():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="a", description="Пусть Илья посмотрит")
    plan, _ = pl.build_plan([t], cycle_id="c")
    # без стикера и assignedUserIds назначений нет: item есть, адресата нет (Q5 §E)
    assert len(plan.items) == 1
    assert plan.items[0].assignments[0].identity_status == "unresolved"
    assert not any(a.delivery_eligible for a in plan.items[0].assignments)


def test_sticker_plus_splitter_and_case():
    r = IdentityResolver(ROSTER)
    t = _t("u1", COL_IN_WORK, title="a", stickers={SA: "Илья + ГОША"})
    from commune_secretary.surveys.identity import collect_assignees

    persons, _ = collect_assignees(t, r)
    names = [p.raw_name for p in persons if p.raw_name]
    assert names == ["Илья", "ГОША"]
    statuses = {p.raw_name: p.status for p in persons if p.raw_name}
    assert statuses["Илья"].value == "resolved"
    assert statuses["ГОША"].value == "resolved"


def test_multiline_name_not_split_by_space():
    assert split_assignees("Леша Мультик") == ["Леша Мультик"]


def test_other_project_board_card_excluded():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", "unknown-column-uuid", title="x")
    plan, _ = pl.build_plan([t], cycle_id="c")
    assert plan.items == []


def test_no_assignee_diagnostic_not_crash():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="без исполнителя")
    plan, _ = pl.build_plan([t], cycle_id="c")
    assert len(plan.items) == 1
    assert plan.unmapped_report[0]["task_uuid"] == "u1"


def test_who_raised_is_not_assignee():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="x", stickers={"ffc60111-b5d0-4f03-b354-1721f00c89dd": "Илья"})
    plan, _ = pl.build_plan([t], cycle_id="c")
    # «Кто поднял вопрос?» не исполнитель: item без доставляемого адресата (Q5 §E)
    assert len(plan.items) == 1
    assert not any(a.delivery_eligible for a in plan.items[0].assignments)


def test_unknown_and_ambiguous():
    r = IdentityResolver([M(1, "Саша"), M(2, "Саша Б", names=["Саша Б"])])
    unknown = r.resolve("Незнакомец")
    assert unknown.status.value == "not_registered"
    # точное имя «Саша Б» однозначно; неоднозначность только у «Саша»? —
    # normalize_name("Саша Б") != "Саша", поэтому точного совпадения у второго нет:
    # «Саша» матчится только по первому участнику. Проверяем точное поведение.
    amb = r.resolve("Саша")
    # только один участник имеет имя, нормализующееся в «саша» — точное
    # совпадение, статус resolved (у «Саша Б» нормализованное имя иное)
    assert amb.status.value == "resolved"
    # двое с одинаковым display_name -> неоднозначность
    r2 = IdentityResolver([M(1, "Саша"), M(2, "Саша")])
    assert r2.resolve("Саша").status.value == "ambiguous_person"


def test_explicit_alias():
    r = IdentityResolver(ROSTER, aliases={"Гоша": 222})
    assert r.resolve("гОшА").member_tg_id == 222


def test_pending_archived_no_dm_states():
    r = IdentityResolver(ROSTER)
    assert r.resolve("Аля").status.value == "not_admitted"
    assert r.resolve("Архивный").status.value == "not_admitted"
    ghost = M(None, "БезТГ")
    ghost.tg_user_id = None
    r2 = IdentityResolver([ghost])
    assert r2.resolve("БезТГ").status.value == "dm_unavailable"


def test_normalized_match_and_no_fuzzy():
    r = IdentityResolver(ROSTER)
    # регистр и внешние пробелы нормализуются
    assert r.resolve("  ИЛЬЯ ").member_tg_id == 111
    # Левенштейн не применяется: опечатка не сопоставляется
    assert r.resolve("Ильяа").status.value == "not_registered"
    # «Илья» и «Ильях» — не один человек
    assert r.resolve("Ильях").status.value == "not_registered"


def test_plan_one_message_per_person_multi_task():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"}),
        _t("u2", COL_WAITING, title="B", stickers={SA: "Илья"}),
        _t("u3", COL_IN_WORK, title="C", stickers={SA: "Яся"}),
    ]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    by = plan.by_recipient()
    assert len(by["Илья"]) == 2
    drafts = pl.build_drafts(plan)
    # ключ группы — идентичность (tg_id 111), не display_name: два пункта в одном черновике
    ilya_drafts = [d for d in drafts.values() if "1. A" in d]
    assert len(ilya_drafts) == 1 and "2. B" in ilya_drafts[0]


def test_task_for_two_people_in_both_surveys():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="Совместная", stickers={SA: "Илья + Гоша"})
    plan, _ = pl.build_plan([t], cycle_id="c")
    by = plan.by_recipient()
    assert "Илья" in by and "Гоша" in by


def test_no_duplicates_within_person_survey():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})
    plan, _ = pl.build_plan([t, t], cycle_id="c")  # тот же объект дважды
    by = plan.by_recipient()
    assert len(by.get("Илья", [])) == 2  # одинаковый uuid = одна и та же задача, дубликат списка
    # но в черновике человек видит каждую задачу как пункт списка items
    # (дублирование списка входов не создаёт второго опроса)
    drafts = pl.build_drafts(plan)
    # ключ группы — идентичность (§27.3), не отображаемое имя
    draft_texts = list(drafts.values())
    assert len(draft_texts) == 1
    assert draft_texts[0].count("1. A") == 1


def test_one_person_two_names_one_survey():
    """§27: стикер «Лёша» + display_name «Алексей» = один черновик, не два."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t1 = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Лёша"})
    t2 = _t("u2", COL_IN_WORK, title="B", stickers={SA: "Алексей"})
    plan, _ = pl.build_plan([t1, t2], cycle_id="c")
    drafts = pl.build_drafts(plan)
    assert len(drafts) == 1, f"ожидался один опрос, получено {len(drafts)}: {list(drafts)}"
    text = next(iter(drafts.values()))
    # оба поручения попали в единственный черновик (группа по tg 111), нумерация сквозная
    assert "1. A" in text
    assert "2. B" in text


def test_assignment_identity_stable():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})
    plan, _ = pl.build_plan([t], cycle_id="c1")
    person = plan.items[0].assignees[0]
    k1 = pl.assignment_key("c1", "u1", person)
    k2 = pl.assignment_key("c1", "u1", person)
    assert k1 == k2
    assert "u1" in k1 and "c1" in k1


def test_evidence_merge_requires_yougle_user_map():
    """§25.3 п.3: без карты yougile-user совместное присутствие = конфликт; с картой и совпадением = объединение."""
    r = IdentityResolver(ROSTER)
    t = _t("u1", COL_IN_WORK, stickers={SA: "Илья"}, assignee_user_ids=["yg-9"])
    src = r.resolve_task(t)
    assert src.conflict is True  # карты нет — консервативно

    # карта есть, но uid вне карты — конфликт остаётся
    r2 = IdentityResolver(ROSTER, yougile_user_map={"yg-8": 111})
    src2 = r2.resolve_task(t)
    assert src2.conflict is True

    # карта совпадает ( yg-9 -> 111 = Илья ) — объединение без конфликта
    r3 = IdentityResolver(ROSTER, yougile_user_map={"yg-9": 111})
    src3 = r3.resolve_task(t)
    assert src3.conflict is False
    assert "match via yougile-user map" in (src3.conflict_detail or "")


def test_section_order_in_model_follows_canon():
    """§21: порядок разделов в MeetingModel.questions — канонический
    (старые → перенесённые → новые), не алфавитный."""

    canon = [s.value for s in _SECTION_ORDER_CANON()]
    model_vals = [q.section.value for q in _MODEL_SECTIONS_FIXTURE()]
    # канон — подпоследовательность не требуется, но порядок значения должен
    # следовать SECTION_ORDER, а не алфавиту
    assert canon.index(model_vals[0]) < canon.index(model_vals[-1])
    # алфавитный порядок дал бы обратное (new < old < carried)
    assert model_vals != sorted(model_vals)


def _SECTION_ORDER_CANON():
    from commune_secretary.meeting.rendering import SECTION_ORDER

    return SECTION_ORDER


def _MODEL_SECTIONS_FIXTURE():
    """Минимальная модель: вопросы во входном порядке new/old/carried (не канон)."""
    from commune_secretary.meeting.models import (
        MeetingHeader,
        MeetingModel,
        Question,
        Section,
        TaskCard,
        TimeBoundaries,
    )

    def q(sec):
        return Question(card=TaskCard(task_uuid=f"u-{sec.value}", title="q"), section=sec)

    # входной порядок: new, old, carried — модель должна пересортировать в канон
    qs = [
        q(Section.NEW_QUESTIONS),
        q(Section.OLD_QUESTIONS),
        q(Section.CARRIED_QUESTIONS),
    ]
    m = MeetingModel(
        page_uuid="p-test",
        meeting_date="2026-12-15",
        header=MeetingHeader(),
        duties=[],
        questions=qs,
        boundaries=TimeBoundaries(meeting_date="2026-12-15"),
    )
    return m.questions


def test_summary_states_separated():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"}),
        _t("u2", COL_WAITING, title="B", stickers={SA: "Яся"}),
        _t("u3", COL_IN_WORK, title="C", stickers={SA: "Аля"}),  # pending — не доставишь
    ]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    ilja = next(p for i in plan.items for p in i.assignees if p.raw_name == "Илья")
    yasya = next(p for i in plan.items for p in i.assignees if p.raw_name == "Яся")
    responses = [
        Response("u1", ilja, AnswerState.ANSWERED, "всё ок"),
        Response("u2", yasya, AnswerState.PARTIALLY_ANSWERED),
    ]
    s = SummaryBuilder().build(plan, responses)
    # точные корзины: u1 ответил, u2 частично, Аля (pending) не опрошена
    assert s.answered == ["u1"]
    assert s.partially == ["u2"]
    assert s.not_polled == ["u3"]
    assert s.no_response == []
    text = render_summary_text(s)
    assert "Не удалось опросить" in text


def test_conflicting_answers_kept_separate():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья + Гоша"})
    plan, _ = pl.build_plan([t], cycle_id="c")
    ilja = next(p for i in plan.items for p in i.assignees if p.raw_name == "Илья")
    gosha = next(p for i in plan.items for p in i.assignees if p.raw_name == "Гоша")
    responses = [
        Response("u1", ilja, AnswerState.ANSWERED, "готово"),
        Response("u1", gosha, AnswerState.PARTIALLY_ANSWERED, "ещё в работе"),
    ]
    s = SummaryBuilder().build(plan, responses)
    rows = [r for r in s.rows if r["task_uuid"] == "u1"]
    assert len(rows) == 2
    states = {r["state"] for r in rows}
    assert states == {"answered", "partially_answered"}  # не слиты в один итог


def test_stale_plan_version_ignored():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})
    plan, _ = pl.build_plan([t], cycle_id="c")
    ilja = plan.items[0].assignees[0]
    responses = [Response("u1", ilja, AnswerState.ANSWERED, plan_version=99)]  # устаревшая версия
    s = SummaryBuilder().build(plan, responses)
    row = s.rows[0]
    assert row["state"] is None  # ответ на старую версию не учитывается
    assert "устаревшая версия" in row["comment"]


def test_response_does_not_change_yougile():
    """Инвариант 17: ответ исполнителя не изменяет карточку."""
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})
    before = (t.completed, t.column_id, dict(t.stickers))
    plan, _ = SurveyPlanner(resolver=IdentityResolver(ROSTER)).build_plan([t], cycle_id="c")
    ilja = plan.items[0].assignees[0]
    SummaryBuilder().build(plan, [Response("u1", ilja, AnswerState.ANSWERED)])
    assert (t.completed, t.column_id, dict(t.stickers)) == before


def test_delivered_regardless_of_answer_state():
    """§19: доставка не смешивается с наличием ответа.

    Опрос допущенному получателю считается доставленным и без ответа;
    состояние ответа описывается отдельно. Дефект: мёртвый тернарник
    в _delivery скрывал это правилом.
    """
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"}),
        _t("u2", COL_WAITING, title="B", stickers={SA: "Яся"}),
    ]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    ilja = next(p for i in plan.items for p in i.assignees if p.raw_name == "Илья")
    yasya = next(p for i in plan.items for p in i.assignees if p.raw_name == "Яся")
    responses = [
        Response("u1", ilja, AnswerState.ANSWERED, "всё ок"),
        Response("u2", yasya, AnswerState.ANSWERED, plan_version=99),  # устаревший
    ]
    s = SummaryBuilder().build(plan, responses)
    row_yes = next(r for r in s.rows if r["task_uuid"] == "u1")
    row_no = next(r for r in s.rows if r["task_uuid"] == "u2")
    # Q5 §G: RESOLVED не доказывает доставку — черновик готов (prepared) в обоих
    # случаях, независимо от наличия/свежести ответа; delivered только по факту.
    assert row_yes["delivery"] == "prepared"
    assert row_no["delivery"] == "prepared"
    # Наличие ответа описывается отдельным полем state.
    assert row_yes["state"] == "answered"
    assert row_no["state"] is None


def test_partially_answered_task_only_part_of_tasks():
    """§19: участник ответил только по части задач — остальные без ответа."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"}),
        _t("u2", COL_IN_WORK, title="B", stickers={SA: "Илья"}),
    ]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    ilja = next(p for i in plan.items for p in i.assignees if p.raw_name == "Илья")
    # Ответ только на одну из двух задач.
    responses = [Response("u1", ilja, AnswerState.ANSWERED, "сделано")]
    s = SummaryBuilder().build(plan, responses)
    row_u1 = next(r for r in s.rows if r["task_uuid"] == "u1")
    row_u2 = next(r for r in s.rows if r["task_uuid"] == "u2")
    assert row_u1["state"] == "answered"
    assert row_u2["state"] is None
    # Обе строки prepared (черновик готов): доставка не доказана (Q5 §G).
    assert row_u1["delivery"] == "prepared"
    assert row_u2["delivery"] == "prepared"


def test_nobody_answered_prepared_is_not_polled():
    """Q6 §4.3 (P2/14): «никто не ответил» при только подготовленных черновиках.

    Старое ожидание ``s.no_response`` нарушало инвариант Q5 §G: prepared
    (черновик готов) не доказывает доставку, поэтому ветка no_response
    недопустима. Поручение не потеряно — оно в not_polled (не опрошено).
    no_response при подтверждённой доставке проверяется в aggregate_recipient
    (tests/surveys/test_q6_delivery_gate.py).
    """
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    s = SummaryBuilder().build(plan, [])
    assert s.answered == [] and s.partially == []
    assert s.no_response == []  # без доказанной доставки «нет ответа» не выносим
    assert s.not_polled == ["u1"]  # поручение отражено как неопрошенное
    text = render_summary_text(s)
    assert "Не удалось опросить: u1" in text
    assert "Не ответили: —" in text


def test_response_for_unknown_task_not_silently_dropped():
    """§19: ответ на карточку вне плана не теряется молча (§22).

    Такой ответ попадает в диагностику сводки; в строки плана он
    не включается и на tally не влияет.
    """
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    ilja = plan.items[0].assignees[0]
    stranger = PersonRef(raw_name="Кто-то", status=RecipientStatus.UNKNOWN_PERSON)
    responses = [
        Response("ghost-task", ilja, AnswerState.ANSWERED, "не та карточка"),
        Response("u1", stranger, AnswerState.ANSWERED, "чужой ответ"),
        Response("u1", ilja, AnswerState.ANSWERED, "норм"),
    ]
    s = SummaryBuilder().build(plan, responses)
    # строки плана не затронуты посторонними ответами
    row = next(r for r in s.rows if r["task_uuid"] == "u1")
    assert row["assignee"] == "Илья"
    assert row["comment"] == "норм"
    # посторонние ответы зафиксированы в диагностике, не потеряны
    assert len(s.unknown_responses) == 2
    kinds = {d["reason"] for d in s.unknown_responses}
    assert kinds == {"unknown_task", "unknown_person"}


def test_updated_response_last_wins():
    """§19: участник изменил ответ — актуален последний, прежний в диагностике."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    ilja = plan.items[0].assignees[0]
    responses = [
        Response("u1", ilja, AnswerState.PARTIALLY_ANSWERED, "ещё работаю"),
        Response("u1", ilja, AnswerState.ANSWERED, "готово"),
    ]
    s = SummaryBuilder().build(plan, responses)
    row = s.rows[0]
    assert row["state"] == "answered"
    assert row["comment"] == "готово"
    superseded = [d for d in s.unknown_responses if d["reason"] == "superseded"]
    assert len(superseded) == 1 and superseded[0]["state"] == "partially_answered"


def test_response_matched_by_identity_not_object():
    """§27.3: ответы сопоставляются по устойчивой идентичности (tg_id), а не
    по объекту PersonRef: два независимых PersonRef одного участника дают
    одинаковый результат."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    same_person = PersonRef(raw_name="Илья", member_tg_id=111, member_display_name="Илья")
    s = SummaryBuilder().build(plan, [Response("u1", same_person, AnswerState.ANSWERED)])
    row = s.rows[0]
    assert row["state"] == "answered"
    assert row["delivery"] == "prepared"  # Q5 §G: RESOLVED не доказывает доставку


def test_not_delivered_row_for_dm_unavailable():
    """§19: получатель без сопоставленного Telegram — не опрошен, не «нет ответа»."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="A", stickers={SA: "БезТГ"})]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    assert plan.items[0].assignees[0].status.value == "not_registered"
    s = SummaryBuilder().build(plan, [])
    row = s.rows[0]
    assert row["delivery"] == "not_planned"
    assert row["state"] is None
    assert row["assignee_status"] == "not_registered"
    # неопрошенная задача попадает в not_polled (не в no_response);
    # причина — в строке: несопоставленное имя с not_registered
    assert s.not_polled == ["u1"] and s.no_response == []
    assert row["assignee"] == "БезТГ"


# ==== Регрессионные тесты по независимой ревизии 16.12.2026 (S-блок) ====


def _two_names_plan(sticker_value):
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: sticker_value})
    plan, _ = pl.build_plan([t], cycle_id="c")
    return plan


def test_same_person_two_refs_one_row_no_double_count():
    """S1 (ревизия 16.12): стикер «Илья + Лёша» — оба имени → tg 111 (алиасы
    одного участника, §26.3). Два PersonRef, один человек → ОДНА строка;
    ответ учитывается один раз (ранее: answered == ['u1', 'u1'] — двойной счёт)."""
    plan = _two_names_plan("Илья + Лёша")
    assignees = plan.items[0].assignees
    assert [p.raw_name for p in assignees] == ["Илья", "Лёша"]
    assert assignees[0].member_tg_id == assignees[1].member_tg_id == 111  # предусловие S1
    s = SummaryBuilder().build(
        plan, [Response("u1", assignees[1], AnswerState.ANSWERED, None, plan.version)]
    )
    rows = [r for r in s.rows if r["task_uuid"] == "u1"]
    assert len(rows) == 1  # один человек = одна строка (S1)
    assert s.answered == ["u1"] and s.answered.count("u1") == 1  # без двойного счёта
    assert rows[0]["state"] == "answered"


def test_stranger_response_not_attributed_to_unmatched_row():
    """S3 (ревизия 16.12): план «БезТГ» (not_registered, tg None); ответ
    чужого PersonRef с tg None не приписывается этой строке — попадает в
    unknown_responses (reason=unknown_person), строка остаётся без ответа."""
    plan = _two_names_plan("БезТГ")
    assert plan.items[0].assignees[0].status.value == "not_registered"
    stranger = PersonRef(raw_name="СовсемДругой", member_tg_id=None)
    s = SummaryBuilder().build(
        plan, [Response("u1", stranger, AnswerState.ANSWERED, "чужой ответ", plan.version)]
    )
    row = s.rows[0]
    assert row["state"] is None  # ревизия S3: ранее чужой ответ приписывался строке
    assert row["comment"] is None
    # not_registered → not_polled (семантика корзин §28; подтверждено тестом :518)
    assert s.answered == [] and s.not_polled == ["u1"] and s.no_response == []
    assert len(s.unknown_responses) == 1
    assert s.unknown_responses[0]["reason"] == "unknown_person"
    assert s.unknown_responses[0]["person"] == "СовсемДругой"


def test_unmatched_tg_none_people_do_not_share_key():
    """S2 (ревизия 16.12): два нерезолвленных исполнителя (tg None) —
    отдельные идентичности: ответ одного не приписывается другому,
    not_polled без дублей."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Незнакомец1 + Незнакомец2"})
    plan, _ = pl.build_plan([t], cycle_id="c")
    n1, n2 = plan.items[0].assignees[0], plan.items[0].assignees[1]
    assert n1.member_tg_id is None and n2.member_tg_id is None  # предусловие S2
    assert n1.raw_name != n2.raw_name
    s = SummaryBuilder().build(plan, [])
    rows = [r for r in s.rows if r["task_uuid"] == "u1"]
    assert len(rows) == 2  # два разных человека — две строки
    assert s.not_polled.count("u1") == 1  # карточка одна; дубль «u1,u1» — дефект S2
    # ответ «Незнакомец1» не виден «Незнакомец2» (разные name-ключи)
    s2 = SummaryBuilder().build(
        plan, [Response("u1", n1, AnswerState.ANSWERED, None, plan.version)]
    )
    by_name = {r["assignee"]: r for r in s2.rows if r["task_uuid"] == "u1"}
    assert by_name["Незнакомец1"]["state"] == "answered"
    assert by_name["Незнакомец2"]["state"] is None


def test_conflict_ignores_superseded_and_stale():
    """S4/S5 (ревизия 16.12): конфликт источников — только по актуальным
    ответам: superseded («изменил ответ») и stale (чужая plan_version)
    ложных противоречий не создают."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})
    plan, _ = pl.build_plan([t], cycle_id="c")
    ilja = plan.items[0].assignees[0]
    # участник изменил ответ: старая версия superseded, обе без комментария
    responses = [
        Response("u1", ilja, AnswerState.PARTIALLY_ANSWERED, None, plan.version),
        Response("u1", ilja, AnswerState.ANSWERED, None, plan.version),
    ]
    s = SummaryBuilder().build(plan, responses)
    row = s.rows[0]
    assert row["state"] == "answered"  # актуален последний
    assert row["conflict"] is False  # ревизия S4/S5: superseded давал ложный конфликт
    # stale-ответ (другая версия плана) тоже не конфликтует
    s2 = SummaryBuilder().build(
        plan, [Response("u1", ilja, AnswerState.PARTIALLY_ANSWERED, None, plan.version + 1)]
    )
    assert s2.rows[0]["conflict"] is False


def test_conflict_real_disagreement_detected():
    """Обратная сторона S4/S5: настоящий конфликт двух разных соисполнителей
    (Илья tg 111, Гоша tg 222) без комментариев — обнаруживается; с
    комментарием — не противоречие (§19/§28.2)."""
    plan = _two_names_plan("Илья + Гоша")
    ilja, gosha = plan.items[0].assignees[0], plan.items[0].assignees[1]
    assert ilja.member_tg_id != gosha.member_tg_id  # два разных человека
    s = SummaryBuilder().build(
        plan,
        [
            Response("u1", ilja, AnswerState.ANSWERED, None, plan.version),
            Response("u1", gosha, AnswerState.PARTIALLY_ANSWERED, None, plan.version),
        ],
    )
    assert s.rows[0]["conflict"] is True
    # с пояснениями — не противоречие (документированная семантика §19/§28.2)
    s2 = SummaryBuilder().build(
        plan,
        [
            Response("u1", ilja, AnswerState.ANSWERED, "готово", plan.version),
            Response("u1", gosha, AnswerState.PARTIALLY_ANSWERED, "в работе", plan.version),
        ],
    )
    assert s2.rows[0]["conflict"] is False


def test_render_dedup_by_identity_not_name():
    """S7 (ревизия 16.12): дедупликация текста сводки — по идентичности
    (person_key), а не по отображаемому имени: строки одного человека на
    разных карточках не сливаются, дубликат item не дублирует текст."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t1 = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})
    t2 = _t("u2", COL_WAITING, title="B", stickers={SA: "Илья"})
    plan, _ = pl.build_plan([t1, t2], cycle_id="c")
    ilja_u1 = plan.items[0].assignees[0]
    ilja_u2 = plan.items[1].assignees[0]
    assert ilja_u1.member_tg_id == ilja_u2.member_tg_id  # один человек, две карточки
    s = SummaryBuilder().build(
        plan,
        [
            Response("u1", ilja_u1, AnswerState.ANSWERED, None, plan.version),
            Response("u2", ilja_u2, AnswerState.ANSWERED, None, plan.version),
        ],
    )
    text = render_summary_text(s)
    assert text.count("Ответственный: Илья") == 2  # обе карточки видны раздельно (S7)
    assert s.answered == ["u1", "u2"]
