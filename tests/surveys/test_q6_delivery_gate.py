"""Q6 §4.2–4.3: личность ≠ допуск к доставке; prepared ≠ «не ответил».

Ревизия deleg_d5a23f75 (2026-12-18) показала:
- (11) IdentityResolver.resolve возвращал RESOLVED для участника с неизвестным
  членством / can_dm=False, а совместимые потребители (SummaryBuilder,
  confirmed_recipients) выводили из RESOLVED право рассылки.
- (14) SummaryBuilder относил prepared-строку без ответа к no_response.

Решение владельца: RESOLVED — установленный устойчивый ID, не право доставки;
допуск везде определяет строгий гейт Assignment.delivery_eligible (Q5 §E);
no_response допустим только при подтверждённой доставке.
"""

from __future__ import annotations

import pytest

from commune_secretary.surveys.identity import IdentityResolver
from commune_secretary.surveys.models import AssigneeSource as Sources
from commune_secretary.surveys.models import (
    DeliveryState,
    PersonRef,
    PollFacts,
    RecipientStatus,
    SurveyPlan,
    SurveyPlanItem,
)
from commune_secretary.surveys.planning import (
    SurveyPlanner,
    collect_assignees_compat,
    ready_groups,
)
from commune_secretary.surveys.summary import SummaryBuilder, aggregate_recipient
from commune_secretary.yougile.config import COL_IN_WORK
from commune_secretary.yougile.models import Task

SA = "067b1910-403f-481f-84a5-2bcc1438ca4d"


class Member:
    def __init__(self, tid, name, state="active", can_dm=True, *, has_can_dm=True):
        self.tg_user_id = tid
        self.display_name = name
        self.membership_state = state
        self.all_names = []
        if has_can_dm:
            self.can_dm = can_dm


def _task(uuid="u1", *, sticker=None, native=(), title="T", public_id="RNDM-1"):
    kw = {}
    if sticker is not None:
        kw["stickers"] = {SA: sticker}
    return Task(
        uuid=uuid,
        public_id=public_id,
        title=title,
        column_id=COL_IN_WORK,
        completed=False,
        archived=False,
        assignee_user_ids=tuple(native),
        **kw,
    )


def _plan(member, *, admin_id=None, map_=None, sticker="Участник А"):
    resolver = IdentityResolver([member], yougile_user_map=map_ or {})
    planner = SurveyPlanner(resolver=resolver, admin_id=admin_id)
    plan, _ = planner.build_plan([_task(sticker=sticker)], cycle_id="c")
    return planner, plan


def _assignment(plan):
    assert len(plan.items) == 1 and plan.items[0].assignments
    return plan.items[0].assignments[0]


def test_resolved_identity_is_not_delivery_permission():
    """RESOLVED сохраняется как личность, но право рассылки даёт только гейт."""
    unknown_state = Member(701, "Участник А", state=None, can_dm=True)
    ref = IdentityResolver([unknown_state]).resolve("Участник А")
    assert ref.status is RecipientStatus.RESOLVED  # личность установлена
    pl, plan = _plan(unknown_state)
    a = _assignment(plan)
    assert a.excluded_reason == "NOT_ADMITTED" and not a.delivery_eligible
    assert ready_groups(plan)[0] == {}
    assert SurveyPlanner.confirmed_recipients(plan) == {}
    docs, _ready = pl.build_recipient_documents(plan)
    assert docs == {}
    row = SummaryBuilder().build(plan, []).rows[0]
    assert row["assignee_status"] == "resolved"  # диагностика личности сохранена
    assert row["delivery"] == DeliveryState.NOT_DELIVERED.value


@pytest.mark.parametrize(
    ("state", "can_dm", "has_can_dm", "reason", "delivery", "eligible", "identity_status"),
    [
        ("active", True, True, None, "prepared", True, "resolved"),
        ("active", False, True, "DM_UNAVAILABLE", "not_delivered", False, "resolved"),
        ("active", None, True, "DM_UNVERIFIED", "not_planned", False, "resolved"),
        ("active", True, False, "DM_UNVERIFIED", "not_planned", False, "resolved"),
        ("pending", True, True, "NOT_ADMITTED", "not_delivered", False, "not_admitted"),
        ("archived", True, True, "NOT_ADMITTED", "not_delivered", False, "not_admitted"),
        (None, True, True, "NOT_ADMITTED", "not_delivered", False, "resolved"),
        (None, False, True, "NOT_ADMITTED", "not_delivered", False, "resolved"),
        ("weird", True, True, "NOT_ADMITTED", "not_delivered", False, "resolved"),
    ],
)
def test_delivery_gate_matrix_sticker_path(
    state, can_dm, has_can_dm, reason, delivery, eligible, identity_status
):
    """Матрица §4.2: членство × can_dm → допуск, доставка, получатели, корзина."""
    m = Member(701, "Участник А", state=state, can_dm=can_dm, has_can_dm=has_can_dm)
    pl, plan = _plan(m)
    a = _assignment(plan)
    assert a.delivery_eligible is eligible
    assert a.excluded_reason == reason
    assert bool(ready_groups(plan)[0]) is eligible
    assert bool(SurveyPlanner.confirmed_recipients(plan)) is eligible
    docs, _ready = pl.build_recipient_documents(plan)
    assert bool(docs) is eligible
    # личность установлена (RESOLVED) независимо от can_dm и неизвестного членства;
    # pending/archived по прежнему контракту resolve() дают NOT_ADMITTED
    assert plan.items[0].assignees[0].status.value == identity_status
    s = SummaryBuilder().build(plan, [])
    row = s.rows[0]
    assert row["delivery"] == delivery
    assert s.no_response == []  # prepared/not_* — не «не ответил»
    assert s.not_polled == ["RNDM-1"]


def test_admin_admitted_via_common_is_admitted():
    """Явно предусмотренный допуск суперадмина идёт через membership.is_admitted."""
    m = Member(701, "Участник А", state=None, can_dm=True)
    pl, plan = _plan(m, admin_id=701)
    a = _assignment(plan)
    assert a.admitted is True and a.delivery_eligible is True
    ready, _ = ready_groups(plan)
    assert list(ready) == [701]
    row = SummaryBuilder().build(plan, []).rows[0]
    assert row["delivery"] == DeliveryState.PREPARED.value


def test_conflict_blocks_all_recipients():
    m1 = Member(701, "Участник А", state="active", can_dm=True)
    m2 = Member(702, "Участник Б", state="active", can_dm=True)
    resolver = IdentityResolver([m1, m2], yougile_user_map={"yg-1": 702})
    planner = SurveyPlanner(resolver=resolver)
    task = _task(sticker="Участник А", native=("yg-1",))
    plan, _ = planner.build_plan([task], cycle_id="c")
    a = _assignment(plan)
    assert a.identity_status == "conflict" and a.excluded_reason == "CONFLICTING_ASSIGNMENT"
    assert not a.delivery_eligible
    assert ready_groups(plan)[0] == {}
    assert SurveyPlanner.confirmed_recipients(plan) == {}
    docs, _ = planner.build_recipient_documents(plan)
    assert docs == {}
    s = SummaryBuilder().build(plan, [])
    assert all(r["delivery"] != DeliveryState.PREPARED.value for r in s.rows)
    assert s.no_response == [] and s.not_polled == ["RNDM-1"]


def test_native_assignment_gate_and_compat_refs():
    """Нативное назначение: активный + can_dm → доставка; pending → нет."""
    m = Member(701, "Участник А", state="active", can_dm=True)
    resolver = IdentityResolver([m], yougile_user_map={"yg-1": 701})
    planner = SurveyPlanner(resolver=resolver)
    task = _task(sticker=None, native=("yg-1",))
    refs, _src = collect_assignees_compat(task, resolver)
    assert len(refs) == 1
    assert refs[0].member_tg_id == 701 and refs[0].status is RecipientStatus.RESOLVED
    plan, _ = planner.build_plan([task], cycle_id="c")
    ready, _ = ready_groups(plan)
    assert list(ready) == [701]
    conf = SurveyPlanner.confirmed_recipients(plan)
    assert list(conf) == ["701"]
    row = SummaryBuilder().build(plan, []).rows[0]
    assert row["delivery"] == DeliveryState.PREPARED.value

    # тот же путь для pending: личность в compat-статусе не «подтверждённый получатель»
    m2 = Member(702, "Участник Б", state="pending", can_dm=True)
    resolver2 = IdentityResolver([m2], yougile_user_map={"yg-2": 702})
    task2 = _task(uuid="u2", sticker=None, native=("yg-2",))
    refs2, _ = collect_assignees_compat(task2, resolver2)
    assert refs2[0].status is RecipientStatus.NOT_ADMITTED
    plan2, _ = SurveyPlanner(resolver=resolver2).build_plan([task2], cycle_id="c")
    assert ready_groups(plan2)[0] == {}
    assert SurveyPlanner.confirmed_recipients(plan2) == {}
    row2 = SummaryBuilder().build(plan2, []).rows[0]
    assert row2["delivery"] == DeliveryState.NOT_DELIVERED.value


def test_legacy_plan_without_assignments_not_deliverable():
    """Совместимый старый план без assignments не даёт права рассылки."""
    person = PersonRef(raw_name="Участник А", member_tg_id=701, status=RecipientStatus.RESOLVED)
    item = SurveyPlanItem(
        task_uuid="u1",
        public_id="RNDM-1",
        title="T",
        url=None,
        column_title=None,
        assignees=[person],
        sources=Sources(),
    )
    plan = SurveyPlan(cycle_id="c", meeting_date=None, collected_at=None, items=[item])
    assert SurveyPlanner.confirmed_recipients(plan) == {}
    s = SummaryBuilder().build(plan, [])
    assert s.rows[0]["delivery"] == DeliveryState.NOT_PLANNED.value
    assert s.not_polled == ["RNDM-1"] and s.no_response == []


@pytest.mark.parametrize(
    ("delivery", "answer", "expected_status", "expected_no_response"),
    [
        ("not_planned", "none", "not_polled", 0),
        ("prepared", "none", "not_polled", 0),  # Q6 §4.3: prepared ≠ no_response
        ("failed", "none", "not_polled", 0),
        ("unknown", "none", "not_polled", 0),
        ("delivered", "none", "no_response", 1),
        ("delivered", "partial", "partially_answered", 0),
        ("delivered", "complete", "answered", 0),
    ],
)
def test_aggregate_recipient_no_response_requires_delivery(
    delivery, answer, expected_status, expected_no_response
):
    """Q5-API, поддерживающий факт доставки: no_response только при delivered."""
    agg = aggregate_recipient((PollFacts(task_uuid="u1", delivery=delivery, answer=answer),))
    assert agg["status"] == expected_status
    assert agg["no_response"] == expected_no_response
