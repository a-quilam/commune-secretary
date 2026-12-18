"""ТЗ Q5 §A: нормативный отбор select_task (§9.2) и натуральная сортировка."""

from __future__ import annotations

from commune_secretary.surveys.planning import stable_task_sort_key
from commune_secretary.surveys.task_selection import (
    ACTIVE_COLUMNS,
    STICKER_ASSIGNEE,
    STICKER_STATUS,
    Selection,
    TaskSelectionFacts,
    facts_from_task,
    select_task,
)
from commune_secretary.yougile.config import COL_FREE_TASKS, COL_IN_WORK, COL_WAITING, YouGileConfig
from commune_secretary.yougile.models import Task

CFG = YouGileConfig()
SA = STICKER_ASSIGNEE


def _sel(f: TaskSelectionFacts) -> tuple[str, str]:
    s, code = select_task(f, CFG)
    return s.value, code


def test_active_column_selected():
    s, code = _sel(
        TaskSelectionFacts(
            correct_board=True, column_id=COL_IN_WORK, complete=False, archived=False
        )
    )
    assert (s, code) == ("selected", "ACTIVE_COLUMN")
    s, code = _sel(
        TaskSelectionFacts(
            correct_board=True, column_id=COL_WAITING, complete=False, archived=False
        )
    )
    assert (s, code) == ("selected", "ACTIVE_COLUMN")


def test_other_board_first_priority():
    """correct_board=False исключает раньше прочих проверок (порядок §9.2)."""
    s, code = _sel(
        TaskSelectionFacts(correct_board=False, column_id="x", complete=True, archived=True)
    )
    assert (s, code) == ("excluded", "OTHER_BOARD")


def test_completed_or_archived_excluded():
    s, code = _sel(
        TaskSelectionFacts(correct_board=True, column_id=COL_IN_WORK, complete=True, archived=False)
    )
    assert (s, code) == ("excluded", "COMPLETED_OR_ARCHIVED")
    s, code = _sel(
        TaskSelectionFacts(correct_board=True, column_id=COL_IN_WORK, complete=False, archived=True)
    )
    assert (s, code) == ("excluded", "COMPLETED_OR_ARCHIVED")


def test_unknown_facts_are_uncertain_not_excluded():
    """None в фактах — честная неполнота (uncertain), не догадка (Q5 §A)."""
    for f in (
        TaskSelectionFacts(
            correct_board=None, column_id=COL_IN_WORK, complete=False, archived=False
        ),
        TaskSelectionFacts(
            correct_board=True, column_id=COL_IN_WORK, complete=None, archived=False
        ),
        TaskSelectionFacts(
            correct_board=True, column_id=COL_IN_WORK, complete=False, archived=None
        ),
        TaskSelectionFacts(correct_board=True, column_id=None, complete=False, archived=False),
    ):
        assert _sel(f) == ("uncertain", "SELECTION_FACTS_UNKNOWN")


def test_terminal_status_conflict_in_active_column():
    s, code = _sel(
        TaskSelectionFacts(
            correct_board=True,
            column_id=COL_IN_WORK,
            complete=False,
            archived=False,
            terminal_status_conflict=True,
        )
    )
    assert (s, code) == ("uncertain", "TERMINAL_STATUS_CONFLICT")
    # «Ждет»/«В работе» на стикере «Статус» — не конфликт: selected
    t = Task(
        uuid="u",
        column_id=COL_WAITING,
        completed=False,
        archived=False,
        raw={},
        stickers={STICKER_STATUS: "Ждет"},
    )
    f = facts_from_task(t, CFG)
    assert f.terminal_status_conflict is False
    assert select_task(f, CFG) == (Selection.SELECTED, "ACTIVE_COLUMN")


def test_free_column_matrix():
    base = dict(correct_board=True, column_id=COL_FREE_TASKS, complete=False, archived=False)
    assert _sel(TaskSelectionFacts(**base, has_explicit_assignment=True)) == (
        "selected",
        "FREE_WITH_ASSIGNMENT",
    )
    assert _sel(TaskSelectionFacts(**base, has_explicit_assignment=None)) == (
        "uncertain",
        "FREE_ASSIGNMENT_OR_STATUS_UNKNOWN",
    )
    assert _sel(
        TaskSelectionFacts(**base, has_explicit_assignment=True, terminal_status_conflict=True)
    ) == ("uncertain", "FREE_ASSIGNMENT_OR_STATUS_UNKNOWN")
    assert _sel(TaskSelectionFacts(**base, has_explicit_assignment=False)) == (
        "excluded",
        "FREE_WITHOUT_ASSIGNMENT",
    )


def test_excluded_columns_codes():
    from commune_secretary.yougile.config import COL_TRANSFER

    base = dict(correct_board=True, column_id=COL_TRANSFER, complete=False, archived=False)
    assert _sel(TaskSelectionFacts(**base, has_explicit_assignment=True)) == (
        "excluded",
        "ASSIGNED_IN_EXCLUDED_COLUMN",
    )
    assert _sel(TaskSelectionFacts(**base, has_explicit_assignment=False)) == (
        "excluded",
        "EXCLUDED_COLUMN",
    )
    assert _sel(TaskSelectionFacts(**base, has_explicit_assignment=None)) == (
        "excluded",
        "EXCLUDED_COLUMN",
    )


def test_unknown_column_uncertain():
    """Доска своя, но колонка вне известных ветвей -> uncertain (§9.2)."""
    s, code = _sel(
        TaskSelectionFacts(correct_board=True, column_id="foreign", complete=False, archived=False)
    )
    assert (s, code) == ("uncertain", "UNKNOWN_COLUMN")


def test_has_explicit_assignment_sources():
    """True: непустой стикер ИЛИ >=1 native; False: оба получены и пусты;
    None: стикер не получен и native пуст (Q5 §A)."""
    t_true_sticker = Task(
        uuid="u", column_id=COL_IN_WORK, completed=False, archived=False, stickers={SA: "Борис"}
    )
    assert facts_from_task(t_true_sticker, CFG).has_explicit_assignment is True
    t_true_native = Task(
        uuid="u",
        column_id=COL_IN_WORK,
        completed=False,
        archived=False,
        raw={},
        assignee_user_ids=("yg-1",),
    )
    assert facts_from_task(t_true_native, CFG).has_explicit_assignment is True
    t_both_empty = Task(
        uuid="u", column_id=COL_IN_WORK, completed=False, archived=False, raw={}, stickers={SA: ""}
    )
    assert facts_from_task(t_both_empty, CFG).has_explicit_assignment is False
    t_sticker_missing = Task(uuid="u", column_id=COL_IN_WORK, completed=False, archived=False)
    assert facts_from_task(t_sticker_missing, CFG).has_explicit_assignment is None


def test_sticker_status_ready_conflict_requires_complete_false():
    """«Готово» + complete=False -> конфликт; «Готово» + complete=True -> нет."""
    t = Task(
        uuid="u",
        column_id=COL_IN_WORK,
        completed=False,
        archived=False,
        stickers={STICKER_STATUS: "Готово"},
    )
    assert facts_from_task(t, CFG).terminal_status_conflict is True
    t2 = Task(
        uuid="u",
        column_id=COL_IN_WORK,
        completed=True,
        archived=False,
        stickers={STICKER_STATUS: "Готово"},
    )
    assert facts_from_task(t2, CFG).terminal_status_conflict is False


def test_obtained_card_without_sticker_key_is_false():
    """Карточка из источника (raw получен) без ключа стикера: карта стикеров
    получена и пуста -> has_explicit_assignment=False (ТЗ Q5 §A, стр. 36);
    «Свободные» без исполнителя исключаются, а не uncertain."""
    t = Task(uuid="u", column_id=COL_FREE_TASKS, completed=False, archived=False, raw={})
    f = facts_from_task(t, CFG)
    assert f.has_explicit_assignment is False
    assert _sel(f) == ("excluded", "FREE_WITHOUT_ASSIGNMENT")


def test_active_columns_constant():
    assert COL_IN_WORK in ACTIVE_COLUMNS and COL_WAITING in ACTIVE_COLUMNS


def test_stable_sort_key_natural():
    """Натуральная сортировка публичного ID (Q5 §E): -9 перед -10; uuid tie-break."""
    keys = [
        stable_task_sort_key(p, u)
        for p, u in (("RNDM-10", "b"), ("RNDM-9", "a"), ("RNDM-100", "c"), ("RNDM-9", "a2"))
    ]
    pairs = list(
        zip(
            keys,
            ["10b", "9a", "100c", "9a2"],
            strict=True,
        )
    )
    ordered = sorted(pairs)
    assert [v for _, v in ordered] == ["9a", "9a2", "10b", "100c"]
    # None public_id сортируется по uuid, не падает
    assert stable_task_sort_key(None, "u") < stable_task_sort_key("RNDM-1", "u")
