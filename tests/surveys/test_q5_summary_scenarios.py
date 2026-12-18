"""ТЗ Q5 §G: aggregate_recipient (§11.2), дедлайн, сценарии §11.3 (1–15).

Список §11.3 в репозитории отсутствует — 15 сценариев восстановлены из
правил §G ТЗ Q5 (фиксируется в отчёте):
 1  dry-run без доставки: все prepared, статус not_polled
 2  доставлено всем, все ответили -> answered
 3  доставлено, никто не ответил -> no_response
 4  доставлено, частичный ответ -> partially_answered
 5  ответ без доставки -> invalid_answer_without_delivery, статус not_polled
 6  доставка failed -> not_polled, счётчик failed_delivery
 7  доставка unknown -> not_polled, счётчик unknown_delivery
 8  can_dm неизвестно -> DM_UNVERIFIED, не в готовом плане
 9  can_dm=False -> DM_UNAVAILABLE
 10 не допущен -> NOT_ADMITTED
 11 конфликт источников -> CONFLICTING_ASSIGNMENT, план без адресата
 12 чужая версия плана -> ответ отвергнут
 13 неизвестный UUID / чужой цикл -> отвергнуты
 14 чужой получатель -> отвергнут
 15 повтор идентичного ответа идемпотентен; иной payload — конфликт
Дополнительно (вне 15): строгое t == deadline отвергается.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from commune_secretary.domain import MembershipState
from commune_secretary.surveys.identity import IdentityResolver
from commune_secretary.surveys.planning import SurveyPlanner, ready_groups
from commune_secretary.surveys.summary import (
    AnswerAcceptor,
    PollFacts,
    accept_response_at,
    aggregate_recipient,
    build_scenario_facts,
    surveys_deadline,
)
from commune_secretary.surveys.task_selection import STICKER_ASSIGNEE
from commune_secretary.yougile.config import COL_IN_WORK
from commune_secretary.yougile.models import Task

SA = STICKER_ASSIGNEE
MSK = timezone(timedelta(hours=3))


class M:
    def __init__(self, tid, dn, state=MembershipState.ACTIVE, can_dm=None):
        self.tg_user_id = tid
        self.display_name = dn
        self.membership_state = state
        self.all_names = []
        self.can_dm = can_dm


def _planner(roster):
    return SurveyPlanner(resolver=IdentityResolver(roster))


def _t(uuid, **kw):
    kw.setdefault("completed", False)
    kw.setdefault("archived", False)
    return Task(uuid=uuid, column_id=COL_IN_WORK, **kw)


def _plan_one(sticker="Борис"):
    roster = [M(111, "Борис", can_dm=True)]
    plan, _ = _planner(roster).build_plan(
        [_t("u1", stickers={SA: sticker})], cycle_id="c1", meeting_date="2026-12-15"
    )
    return plan


# ==== §11.2 aggregate_recipient ====


def test_aggregate_duplicate_task_raises():
    rows = (
        PollFacts(task_uuid="u1", delivery="delivered"),
        PollFacts(task_uuid="u1", delivery="delivered"),
    )
    with pytest.raises(ValueError, match="duplicate expected task"):
        aggregate_recipient(rows)


def test_aggregate_dry_run_all_prepared_not_polled():
    """Сценарий 1: dry-run без моделирования доставки — все prepared, статус
    not_polled, никто не «не ответивший»."""
    out = aggregate_recipient((PollFacts(task_uuid="u1", delivery="prepared"),))
    assert out["status"] == "not_polled"
    assert out["prepared"] == 1 and out["delivered"] == 0
    assert out["no_response"] == 0 and out["completed"] == 0


def test_aggregate_answered_and_no_response():
    """Сценарии 2–3."""
    out = aggregate_recipient((PollFacts(task_uuid="u1", delivery="delivered", answer="complete"),))
    assert out["status"] == "answered" and out["completed"] == 1
    out2 = aggregate_recipient((PollFacts(task_uuid="u1", delivery="delivered"),))
    assert out2["status"] == "no_response" and out2["no_response"] == 1


def test_aggregate_partial_and_failed_and_unknown():
    """Сценарии 4, 6, 7."""
    p = aggregate_recipient((PollFacts(task_uuid="u1", delivery="delivered", answer="partial"),))
    assert p["status"] == "partially_answered" and p["partial"] == 1
    f = aggregate_recipient((PollFacts(task_uuid="u1", delivery="failed"),))
    assert f["status"] == "not_polled" and f["failed_delivery"] == 1
    u = aggregate_recipient((PollFacts(task_uuid="u1", delivery="unknown"),))
    assert u["status"] == "not_polled" and u["unknown_delivery"] == 1


def test_aggregate_answer_without_delivery_is_invalid():
    """Сценарий 5: RESOLVED/can_dm не доказывают доставку; ответ без доставки
    сохраняется в диагностике, без искусственного receipt."""
    out = aggregate_recipient(
        (PollFacts(task_uuid="u1", delivery="prepared", answer="complete", invalid=True),)
    )
    assert out["status"] == "not_polled"
    assert out["invalid"] == 1 and out["completed"] == 1  # факт ответа виден отдельно


def test_aggregate_two_assignees_separate_rows():
    """Два исполнителя одной задачи — ответы раздельно, не голосуются (§G)."""
    rows = (
        PollFacts(task_uuid="u1", delivery="delivered", answer="complete"),
        PollFacts(task_uuid="u1", delivery="delivered"),
    )
    with pytest.raises(ValueError):
        aggregate_recipient(rows)  # один получатель не может дважды иметь задачу
    a = aggregate_recipient((PollFacts(task_uuid="u1", delivery="delivered", answer="complete"),))
    b = aggregate_recipient((PollFacts(task_uuid="u1", delivery="delivered"),))
    assert a["status"] == "answered" and b["status"] == "no_response"


def test_aggregate_counters_separate():
    rows = (
        PollFacts(task_uuid="u1", delivery="delivered", answer="complete"),
        PollFacts(task_uuid="u2", delivery="prepared"),
        PollFacts(task_uuid="u3", delivery="failed"),
        PollFacts(task_uuid="u4", delivery="unknown"),
        PollFacts(task_uuid="u5", delivery="not_planned"),
    )
    out = aggregate_recipient(rows)
    assert out["expected"] == 5
    assert out["delivered"] == 1 and out["prepared"] == 1
    assert out["failed_delivery"] == 1 and out["unknown_delivery"] == 1
    assert out["not_planned"] == 1 and out["invalid"] == 0


# ==== Дедлайн: строго t < вторник 21:30 MSK ====


def test_deadline_strict_equality_rejected():
    """t == вторник 21:30 MSK — отвергнуто; за секунду до — принято (§G)."""
    d = surveys_deadline(datetime(2026, 12, 15, 12, 0, tzinfo=MSK))
    assert (d.weekday(), d.hour, d.minute) == (1, 21, 30)
    assert accept_response_at(d - timedelta(seconds=1)) is True
    assert accept_response_at(d) is False
    assert accept_response_at(d + timedelta(minutes=1)) is False


def test_deadline_next_tuesday_for_new_cycle():
    """После вторника 21:30 активен дедлайн следующего вторника (цикл)."""
    now = datetime(2026, 12, 15, 22, 0, tzinfo=MSK)  # вторник 22:00
    d = surveys_deadline(now)
    assert d == datetime(2026, 12, 22, 21, 30, tzinfo=MSK)
    assert accept_response_at(now) is True


# ==== Сценарии 8–11: недопуск адресата по причинам допуска/can_dm ====


def _roster_plan(roster, sticker):
    plan, _ = _planner(roster).build_plan([_t("u1", stickers={SA: sticker})], cycle_id="c1")
    return plan


def test_scenario_8_can_dm_unknown_excluded():
    plan = _roster_plan([M(111, "Борис", can_dm=None)], "Борис")
    a = plan.items[0].assignments[0]
    assert a.excluded_reason == "DM_UNVERIFIED" and not a.delivery_eligible
    assert ready_groups(plan)[0] == {}


def test_scenario_9_can_dm_false_excluded():
    plan = _roster_plan([M(111, "Борис", can_dm=False)], "Борис")
    assert plan.items[0].assignments[0].excluded_reason == "DM_UNAVAILABLE"


def test_scenario_10_not_admitted_excluded():
    plan = _roster_plan([M(111, "Борис", MembershipState.PENDING, can_dm=True)], "Борис")
    assert plan.items[0].assignments[0].excluded_reason == "NOT_ADMITTED"


def test_scenario_11_conflicting_assignment_card_excluded_from_delivery():
    """Сценарий 11: конфликт двух источников (RNDM-141-образный) — карточка
    целиком не в доставляемом плане; оба множества и значения сохранены."""
    from commune_secretary.surveys.identity import IdentityResolver

    roster = [M(111, "Борис", can_dm=True), M(222, "Тимур", can_dm=True)]
    planner = SurveyPlanner(resolver=IdentityResolver(roster, yougile_user_map={"yg-9": 222}))
    plan, _ = planner.build_plan(
        [_t("u141", stickers={SA: "Борис"}, assignee_user_ids=("yg-9",))], cycle_id="c1"
    )
    item = plan.items[0]
    assert item.merge_code == "CONFLICTING_ASSIGNMENT"
    assert not any(a.delivery_eligible for a in item.assignments)
    ready, _ = ready_groups(plan)
    assert ready == {}  # ни один из возможных адресатов не в доставляемом плане
    # оба множества сохранены: стикер в sources, native в assigned_user_ids
    assert item.sources.sticker_names == ["Борис"]
    assert item.sources.assigned_user_ids == ["yg-9"]


# ==== Сценарии 12–15: приём ответов AnswerAcceptor ====


def _acceptor():
    plan = _roster_plan([M(111, "Борис", can_dm=True)], "Борис")
    return plan, AnswerAcceptor(plan)


BEFORE = datetime(2026, 12, 10, 12, 0, tzinfo=MSK)  # заведомо до дедлайна


def test_scenario_12_stale_plan_version_rejected():
    plan, acc = _acceptor()
    ok, code = acc.accept(
        cycle_id="c1",
        plan_version=plan.version + 1,
        task_uuid="u1",
        tg_user_id=111,
        payload={},
        now=BEFORE,
    )
    assert ok is False and code == "stale_plan_version"


def test_scenario_13_foreign_cycle_and_unknown_uuid_rejected():
    plan, acc = _acceptor()
    ok, code = acc.accept(
        cycle_id="other",
        plan_version=plan.version,
        task_uuid="u1",
        tg_user_id=111,
        payload={},
        now=BEFORE,
    )
    assert (ok, code) == (False, "foreign_cycle")
    ok, code = acc.accept(
        cycle_id="c1",
        plan_version=plan.version,
        task_uuid="ghost",
        tg_user_id=111,
        payload={},
        now=BEFORE,
    )
    assert (ok, code) == (False, "unknown_task")


def test_scenario_14_wrong_recipient_rejected():
    plan, acc = _acceptor()
    ok, code = acc.accept(
        cycle_id="c1",
        plan_version=plan.version,
        task_uuid="u1",
        tg_user_id=999,
        payload={},
        now=BEFORE,
    )
    assert (ok, code) == (False, "unknown_recipient")


def test_scenario_15_idempotent_repeat_and_payload_conflict():
    plan, acc = _acceptor()
    kw = dict(cycle_id="c1", plan_version=plan.version, task_uuid="u1", tg_user_id=111, now=BEFORE)
    ok, code = acc.accept(payload={"state": "answered"}, **kw)
    assert (ok, code) == (True, "accepted")
    ok, code = acc.accept(payload={"state": "answered"}, **kw)
    assert (ok, code) == (True, "idempotent")  # повтор идентичного — без изменений
    ok, code = acc.accept(payload={"state": "partial"}, **kw)
    assert (ok, code) == (False, "conflicting_payload")  # иной payload — конфликт


def test_deadline_in_acceptor_rejects_at_deadline():
    plan, acc = _acceptor()
    d = surveys_deadline(datetime(2026, 12, 10, 12, 0, tzinfo=MSK))
    kw = dict(cycle_id="c1", plan_version=plan.version, task_uuid="u1", tg_user_id=111)
    ok, code = acc.accept(payload={}, now=d, **kw)
    assert (ok, code) == (False, "deadline_passed")
    ok, code = acc.accept(payload={}, now=d - timedelta(days=1), **kw)
    assert (ok, code) == (True, "accepted")


# ==== CLI-сценарный конструктор: детерминированность ====


def test_scenario_facts_dry_run_and_unknown_scenario():
    plan = _roster_plan([M(111, "Борис", can_dm=True)], "Борис")
    facts, events = build_scenario_facts(plan, "s01_dry_run")
    assert facts[111][0].delivery == "prepared" and events == []
    with pytest.raises(ValueError, match="unknown scenario"):
        build_scenario_facts(plan, "nope")
