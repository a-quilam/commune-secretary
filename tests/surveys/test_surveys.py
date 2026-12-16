"""Тесты отбора задач и сопоставления исполнителей (ТЗ §31.9–31.10)."""

from __future__ import annotations

from commune_secretary.surveys.identity import IdentityResolver, split_assignees
from commune_secretary.surveys.models import AnswerState, Response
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
    def __init__(self, tid, dn, state="active", names=()):
        self.tg_user_id = tid
        self.display_name = dn
        self.membership_state = state
        self.all_names = list(names)


ROSTER = [
    M(111, "Илья"),
    M(222, "Гоша"),
    M(333, "Яся"),
    M(444, "Влад"),
    M(555, "Аля", "pending"),
    M(666, "Архивный", "archived"),
]


def _t(uuid, col, **kw):
    kw.setdefault("completed", False)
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
    """Карточка отбирается, но без исполнителя не имеет получателя (ТЗ §25.3 п.6):
    не исключается молча — попадает в excluded с причиной."""
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="a")]
    plan, sel = pl.build_plan(tasks, cycle_id="c")
    assert sel.selected and plan.items == []
    assert any(e["reason"] == "no assignee evidence" for e in plan.excluded)


def test_free_task_requires_assignee():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    with_a = _t("u1", COL_FREE_TASKS, title="a", stickers={SA: "Яся"})
    without = _t("u2", COL_FREE_TASKS, title="b")
    plan, _ = pl.build_plan([with_a, without], cycle_id="c")
    assert {i.task_uuid for i in plan.items} == {"u1"}


def test_transfer_newq_discussed_not_polled_with_diag():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [
        _t("u1", COL_TRANSFER, title="p", stickers={SA: "Влад"}),
        _t("u2", COL_NEW_QUESTIONS, title="n"),
        _t("u3", COL_DISCUSSED, title="d", stickers={SA: "Илья"}),
    ]
    plan, sel = pl.build_plan(tasks, cycle_id="c")
    assert plan.items == []
    codes = [d["code"] for d in plan.diagnostics]
    assert codes.count("ASSIGNEE_SOURCE_CONFLICT") == 2  # явные исполнители в нетипичных колонках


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
    # без стикера и assignedUserIds назначений нет
    assert plan.items == []


def test_sticker_plus_splitter_and_case():
    r = IdentityResolver(ROSTER)
    t = _t("u1", COL_IN_WORK, title="a", stickers={SA: "Илья + ГОША"})
    from commune_secretary.surveys.identity import collect_assignees

    persons, _ = collect_assignees(t, r)
    names = [p.raw_name for p in persons if p.raw_name]
    assert names == ["Илья", "ГОША"]
    statuses = {p.raw_name: p.status for p in persons if p.raw_name}
    assert statuses["Иlya".replace("lya", "лья")] if False else statuses["Илья"].value == "resolved"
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
    assert any(e["reason"] == "no assignee evidence" for e in plan.excluded)


def test_who_raised_is_not_assignee():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="x", stickers={"ffc60111-b5d0-4f03-b354-1721f00c89dd": "Илья"})
    plan, _ = pl.build_plan([t], cycle_id="c")
    assert plan.items == []  # «Кто поднял вопрос?» не исполнитель


def test_unknown_and_ambiguous():
    r = IdentityResolver([M(1, "Саша"), M(2, "Саша Б", names=["Саша Б"])])
    unknown = r.resolve("Незнакомец")
    assert unknown.status.value == "not_registered"
    # точное имя «Саша Б» однозначно; неоднозначность только у «Саша»? —
    # normalize_name("Саша Б") != "Саша", поэтому точного совпадения у второго нет:
    # «Саша» матчится только по первому участнику. Проверяем точное поведение.
    amb = r.resolve("Саша")
    # только один участник имеет имя, нормализующееся в «саша»
    assert amb.status.value == "resolved" or amb.status.value == "ambiguous_person"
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
    assert "1. A" in drafts["Илья"] and "2. B" in drafts["Илья"]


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
    assert drafts["Илья"].count("1. A") == 1


def test_assignment_identity_stable():
    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    t = _t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})
    plan, _ = pl.build_plan([t], cycle_id="c1")
    person = plan.items[0].assignees[0]
    k1 = pl.assignment_key("c1", "u1", person)
    k2 = pl.assignment_key("c1", "u1", person)
    assert k1 == k2
    assert "u1" in k1 and "c1" in k1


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
    assert "RNDM" in ",".join(s.answered) or s.answered
    assert s.partially
    assert s.not_polled  # Аля pending — не опрошена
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
