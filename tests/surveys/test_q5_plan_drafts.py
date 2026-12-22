"""ТЗ Q5 §E–F: план, назначения, готовые группы, нормативный черновик."""

from __future__ import annotations

from commune_secretary.domain import MembershipState
from commune_secretary.surveys.identity import IdentityResolver
from commune_secretary.surveys.planning import (
    ANSWER_ACTIONS,
    SurveyPlanner,
    poll_row_key,
    ready_groups,
)
from commune_secretary.surveys.task_selection import STICKER_ASSIGNEE
from commune_secretary.yougile.config import COL_IN_WORK, YouGileConfig
from commune_secretary.yougile.models import Task

SA = STICKER_ASSIGNEE
CFG = YouGileConfig()


class M:
    def __init__(self, tid, dn, state=MembershipState.ACTIVE, names=(), can_dm=None):
        self.tg_user_id = tid
        self.display_name = dn
        self.membership_state = state
        self.all_names = list(names)
        self.can_dm = can_dm


ROSTER = [
    M(111, "Борис", can_dm=True),
    M(222, "Тимур", can_dm=True),
    M(333, "Кира", can_dm=True),
    M(555, "Лера", MembershipState.PENDING, can_dm=True),
    M(444, "Глеб", can_dm=None),  # нет свидетельства can_dm
    M(666, "Федя", can_dm=False),
]


def _planner(**kw):
    return SurveyPlanner(resolver=IdentityResolver(ROSTER), **kw)


def _t(uuid, col=COL_IN_WORK, **kw):
    kw.setdefault("completed", False)
    kw.setdefault("archived", False)
    kw.setdefault("raw", {})
    return Task(uuid=uuid, column_id=col, **kw)


def _plan(tasks, **kw):
    planner_kw = {}
    for k in ("admin_id",):
        if k in kw:
            planner_kw[k] = kw.pop(k)
    return SurveyPlanner(resolver=IdentityResolver(ROSTER), **planner_kw).build_plan(
        tasks, cycle_id="c1", meeting_date="2026-12-15", **kw
    )


def eligible_ids(plan):
    return {
        (i.task_uuid, a.tg_user_id)
        for i in plan.items
        for a in i.assignments
        if a.delivery_eligible
    }


# ==== §E: один item на отобранное поручение, даже без адресата ====


def test_item_even_without_addressee():
    plan, _ = _plan([_t("u1")])
    assert len(plan.items) == 1
    # полученный пустой native и отсутствующий стикер — назначений нет (Q5 §D)
    assert not any(a.delivery_eligible for a in plan.items[0].assignments)
    assert plan.unmapped_report[0]["task_uuid"] == "u1"


def test_unassigned_when_no_evidence_at_all():
    """Ни один источник не содержит назначения -> UNASSIGNED (Q5 §D)."""
    from commune_secretary.surveys.identity import merge_assignment_sources
    from commune_secretary.surveys.models import IdentitySet

    code = merge_assignment_sources(IdentitySet(present=False), IdentitySet(present=False))[1]
    assert code == "UNASSIGNED"


def test_assignment_reasons_matrix():
    tasks = [
        _t("ok", stickers={SA: "Борис"}),
        _t("nover", stickers={SA: "Глеб"}),  # can_dm None
        _t("nodm", stickers={SA: "Федя"}),  # can_dm False
        _t("pending", stickers={SA: "Лера"}),
        _t("stranger", stickers={SA: "Незнакомец"}),
        _t("ambig", stickers={SA: "Двое"}),  # не в реестре -> unresolved
    ]
    plan, _ = _plan(tasks)
    reasons = {}
    for i in plan.items:
        for a in i.assignments:
            reasons[i.task_uuid] = (a.excluded_reason, a.delivery_eligible)
    assert reasons["ok"] == (None, True)
    assert reasons["nover"][0] == "DM_UNVERIFIED"
    assert reasons["nodm"][0] == "DM_UNAVAILABLE"
    assert reasons["pending"][0] == "NOT_ADMITTED"
    assert reasons["stranger"][0] == "UNRESOLVED"
    assert eligible_ids(plan) == {("ok", 111)}


def test_conflicting_sources_no_deliverable_addressee():
    """0.2.1: неизвестный нативный UUID — неполнота, а не конфликт.

    Подтверждённые соисполнители стикера получают назначение независимо;
    неизвестный UUID остаётся диагностируемой неопределённостью.
    """
    from commune_secretary.surveys.models import AssigneeSource

    plan, _ = _plan([_t("u141", stickers={SA: "Борис + Тимур"}, assignee_user_ids=("yg-x",))])
    item = plan.items[0]
    assert eligible_ids(plan) == {("u141", 111), ("u141", 222)}
    assert item.merge_code == "PARTIAL_IDENTITY"
    assert any(a.tg_user_id == 111 and a.delivery_eligible for a in item.assignments)
    assert any(a.tg_user_id == 222 and a.delivery_eligible for a in item.assignments)
    assert all(a.tg_user_id is None for a in item.assignments if a.tg_user_id is None)
    src = item.sources
    assert isinstance(src, AssigneeSource)
    assert src.sticker_names == ["Борис", "Тимур"]  # оба источника сохранены
    assert src.assigned_user_ids == ["yg-x"]


def test_partial_identity_code_preserved_on_item():
    plan, _ = _plan([_t("u141", stickers={SA: "Борис + Тимур"}, assignee_user_ids=("yg-x",))])
    assert plan.items[0].merge_code == "PARTIAL_IDENTITY"
    assert plan.items[0].selection_code == "ACTIVE_COLUMN"  # отбор по колонке не зависим


def test_real_native_conflict_still_blocks_only_that_card():
    """Полностью распознанный стикер + подтверждённый чужой native = конфликт."""
    from commune_secretary.surveys.identity import IdentityResolver

    planner = SurveyPlanner(
        resolver=IdentityResolver(ROSTER, yougile_user_map={"yg-kira": 333})
    )
    plan, _ = planner.build_plan(
        [_t("u-conf", stickers={SA: "Борис"}, assignee_user_ids=("yg-kira",))],
        cycle_id="c1",
        meeting_date="2026-12-15",
    )
    item = plan.items[0]
    assert item.merge_code == "CONFLICTING_ASSIGNMENT"
    assert not any(a.delivery_eligible for a in item.assignments)


def test_row_key_and_grouping_by_numeric_id():
    """Ключ строки (cycle_id, plan_version, task_uuid, tg_user_id); группировка
    только по числовому tg id (Q5 §E)."""
    assert poll_row_key("c1", 3, "u1", 111) == ("c1", 3, "u1", 111)
    plan, _ = _plan([_t("u1", stickers={SA: "Борис + Тимур"})])
    ready, conflicts = ready_groups(plan)
    assert set(ready) == {111, 222}  # числовые ключи, два опроса
    assert not conflicts


# ==== §E: ready_groups ====


def test_ready_groups_identical_duplicate_one_row():
    plan, _ = _plan([_t("u1", stickers={SA: "Борис"})])
    plan.items.append(plan.items[0])  # идентичный дубль
    ready, conflicts = ready_groups(plan)
    assert len(ready[111]) == 1
    assert not conflicts


def test_ready_groups_conflicting_duplicate_excluded_with_diagnostic():
    plan, _ = _plan([_t("u1", title="A", stickers={SA: "Борис"})])
    clone = _t("u1", title="ДРУГОЕ", stickers={SA: "Борис"})
    assignments, code = _planner()._build_assignments(clone, plan.items[0].sources)
    plan.items.append(
        type(plan.items[0])(
            **{**plan.items[0].__dict__, "title": "ДРУГОЕ", "assignments": assignments}
        )
    )
    ready, conflicts = ready_groups(plan)
    assert 111 not in ready  # карточка исключена из готового плана
    assert any(c["code"] == "DUPLICATE_TASK_CONFLICT" for c in conflicts)


def test_ready_groups_empty_key_not_allowed():
    plan, _ = _plan([_t("u1", stickers={SA: "Незнакомец"})])
    ready, _ = ready_groups(plan)
    assert ready == {}  # нет числового ключа — нет группы


def test_two_tasks_same_person_one_group_sorted():
    plan, _ = _plan(
        [
            _t("u10", public_id="RNDM-10", stickers={SA: "Борис"}),
            _t("u9", public_id="RNDM-9", stickers={SA: "Борис"}),
        ]
    )
    ready, _ = ready_groups(plan)
    assert [i.public_id for i in ready[111]] == ["RNDM-9", "RNDM-10"]


# ==== §E: провенанс плана ====


def test_plan_provenance_and_dry_run():
    plan, _ = _plan(
        [_t("u1", stickers={SA: "Борис"})],
        snapshot_checksum="abc123",
        roster_version="r7",
        page_complete=False,
    )
    assert plan.snapshot_checksum == "abc123"
    assert plan.roster_version == "r7"
    assert plan.status == "partial"  # неполный снимок
    assert plan.dry_run is True and plan.actual_delivery is False
    assert plan.rules_version
    assert len(plan.selection_rows) == 1  # строка решения на каждую карточку
    row = plan.selection_rows[0]
    assert row["selection"] == "selected" and row["code"] == "ACTIVE_COLUMN"


def test_selection_row_for_every_card():
    from commune_secretary.yougile.config import COL_TRANSFER

    plan, _ = _plan([_t("u1", stickers={SA: "Борис"}), _t("u2", col=COL_TRANSFER, completed=False)])
    assert len(plan.selection_rows) == 2


# ==== §F: нормативный черновик ====


def test_draft_exact_normative_shape():
    plan, _ = _plan([_t("u1", public_id="RNDM-141", title="Починить кран", stickers={SA: "Борис"})])
    planner = _planner()
    docs, ready = planner.build_recipient_documents(plan)
    assert list(docs) == ["recipient-001.md"]
    text = docs["recipient-001.md"]
    assert text.startswith("Опрос по поручениям к собранию 15.12.2026\n")
    assert "Борис, у тебя 1 открытых поручений." in text
    assert "1. Починить кран (RNDM-141)" in text
    assert "   Состояние в YouGile: В работе" in text
    # ссылка не подтверждена: PUBLIC-ID без выдуманного URL
    assert "   Ссылка: RNDM-141 (ссылка не подтверждена)" in text
    assert text.rstrip().endswith(
        "Отметь актуальное состояние каждого поручения.\nПри необходимости оставь комментарий."
    )


def test_draft_verified_link_used_when_present():
    plan, _ = _plan(
        [
            _t(
                "u1",
                public_id="RNDM-1",
                title="A",
                stickers={SA: "Борис"},
                url="https://yougile.example/#RNDM-1",
            )
        ]
    )
    planner = _planner()
    docs, _ = planner.build_recipient_documents(plan)
    assert "   Ссылка: https://yougile.example/#RNDM-1" in docs["recipient-001.md"]


def test_no_docs_for_unconfirmed_addressees_private_report_only():
    """Недоставляемые документы не создаются; общий приватный отчёт о
    несопоставленных назначениях (Q5 §F)."""
    plan, _ = _plan([_t("u1", stickers={SA: "Незнакомец"}), _t("u2", stickers={SA: "Лера"})])
    planner = _planner()
    docs, ready = planner.build_recipient_documents(plan)
    assert docs == {} and ready == {}
    assert plan.recipient_index == {}
    uuids = {r["task_uuid"] for r in plan.unmapped_report}
    assert uuids == {"u1", "u2"}


def test_recipient_filenames_no_names_no_traversal():
    plan, _ = _plan([_t("u1", stickers={SA: "Борис"}), _t("u2", stickers={SA: "Тимур"})])
    planner = _planner()
    docs, _ = planner.build_recipient_documents(plan)
    assert sorted(docs) == ["recipient-001.md", "recipient-002.md"]
    # приватная карта индекса внутри плана: tg id -> номер
    assert set(plan.recipient_index) == {"111", "222"}
    for name in docs:
        assert "/" not in name and ".." not in name


def test_actions_only_answerstate_enum():
    """Машинный артефакт: доступные действия — только значения AnswerState (§F)."""
    from commune_secretary.surveys.models import AnswerState

    assert set(ANSWER_ACTIONS) == {s.value for s in AnswerState}


def test_partial_native_item_has_selection_code():
    plan, _ = _plan([_t("u141", stickers={SA: "Борис"}, assignee_user_ids=("yg-x",))])
    assert plan.items[0].selection_code == "ACTIVE_COLUMN"
    assert plan.items[0].merge_code == "PARTIAL_IDENTITY"
    assert eligible_ids(plan) == {("u141", 111)}
