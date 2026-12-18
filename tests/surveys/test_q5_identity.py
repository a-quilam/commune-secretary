"""ТЗ Q5 §C–D: строгий реестр, индекс имён, слияние источников назначения."""

from __future__ import annotations

from commune_secretary.domain import MembershipState
from commune_secretary.surveys.identity import (
    MemberView,
    build_name_index,
    membership_state_enum,
    merge_assignment_sources,
    normalize_name,
    split_assignees,
)
from commune_secretary.surveys.models import IdentitySet


class M:
    def __init__(self, tid, dn, state=MembershipState.ACTIVE, names=(), can_dm=None):
        self.tg_user_id = tid
        self.display_name = dn
        self.membership_state = state
        self.all_names = list(names)
        self.can_dm = can_dm


# ==== §D normalize_name ====


def test_normalize_name_nfc_casefold_spaces():
    assert normalize_name("  Борис   Петров ") == "борис петров"
    assert normalize_name("Ёлка") == "ёлка"  # ё сохраняется
    assert normalize_name("Борис,") == "борис,"  # пунктуация сохраняется
    assert normalize_name("A\u0301B") == normalize_name("ÁB")  # NFC


def test_split_only_plus():
    """Разделитель нескольких ответственных — только «+» (Q5 §D)."""
    assert split_assignees("Борис + Тимур") == ["Борис", "Тимур"]
    assert split_assignees("Борис, Тимур / Кира и Глеб") == ["Борис, Тимур / Кира и Глеб"]
    assert split_assignees("Борис-Тимур") == ["Борис-Тимур"]
    # пустая часть после «+» отбрасывается при разбиении (диагностика в planner)
    assert split_assignees("Борис + ") == ["Борис"]


# ==== §D build_name_index ====


def test_name_index_name_to_set_not_single_winner():
    idx = build_name_index([M(1, "Саша"), M(2, "Саша")])
    assert idx["саша"] == {1, 2}  # два человека с одинаковым именем — неоднозначность


def test_name_index_two_names_one_person_merged():
    """Два разных имени одного человека объединяются по tg_user_id (Q5 §D)."""
    idx = build_name_index([M(1, "Сергей", names=["Серёжа"])])
    assert idx["сергей"] == {1} and idx["серёжа"] == {1}


def test_alias_to_missing_record_not_creates_member():
    idx = build_name_index([M(1, "Борис")], explicit_aliases={"Призрак": 999})
    assert "призрак" not in idx  # псевдоним на отсутствующую запись не создаёт участника
    idx2 = build_name_index([M(1, "Борис")], explicit_aliases={"Кот": 1})
    assert idx2["кот"] == {1}


def test_membership_state_enum_strict():
    """Неизвестное/отсутствующее состояние НЕ становится active (Q5 §C)."""
    assert membership_state_enum(None) is None
    assert membership_state_enum("weird") is None
    assert membership_state_enum("active") is MembershipState.ACTIVE
    assert membership_state_enum(MembershipState.PENDING) is MembershipState.PENDING


def test_member_view_admission_strict():
    from commune_secretary.membership import is_admitted

    unknown = MemberView(tg_user_id=5, display_name="X", membership_state=None)
    assert is_admitted(unknown.as_admission_member()) is False
    active = MemberView(tg_user_id=5, display_name="X", membership_state=MembershipState.ACTIVE)
    assert is_admitted(active.as_admission_member()) is True


# ==== §D merge_assignment_sources ====

ID1 = IdentitySet(ids=frozenset({1}), present=True)
ID1_SAME = IdentitySet(ids=frozenset({1}), present=True)
ID2 = IdentitySet(ids=frozenset({2}), present=True)
UNRES = IdentitySet(ids=frozenset(), unresolved=("Кто-то",), present=True)
EMPTY_PRESENT = IdentitySet(ids=frozenset(), present=True)
ABSENT = IdentitySet(present=False)
INCOMPLETE = IdentitySet(ids=frozenset({1}), present=True, complete=False)


def test_merge_incomplete_source_first():
    assert merge_assignment_sources(INCOMPLETE, ID1) == (
        frozenset(),
        "ASSIGNMENT_SOURCE_INCOMPLETE",
    )
    assert merge_assignment_sources(ABSENT, INCOMPLETE) == (
        frozenset(),
        "ASSIGNMENT_SOURCE_INCOMPLETE",
    )


def test_merge_both_present():
    assert merge_assignment_sources(ID1, ID1_SAME) == (frozenset({1}), "SOURCES_MATCH")
    assert merge_assignment_sources(ID1, ID2) == (frozenset(), "CONFLICTING_ASSIGNMENT")
    assert merge_assignment_sources(ID1, UNRES) == (frozenset(), "CONFLICTING_ASSIGNMENT")
    assert merge_assignment_sources(EMPTY_PRESENT, EMPTY_PRESENT) == (
        frozenset(),
        "ASSIGNMENT_UNRESOLVED",
    )


def test_merge_one_present():
    assert merge_assignment_sources(ABSENT, ABSENT) == (frozenset(), "UNASSIGNED")
    assert merge_assignment_sources(ID1, ABSENT) == (frozenset({1}), "IDENTITY_RESOLVED")
    assert merge_assignment_sources(UNRES, ABSENT) == (frozenset(), "PARTIAL_IDENTITY")
    assert merge_assignment_sources(ABSENT, ID2) == (frozenset({2}), "IDENTITY_RESOLVED")


def test_conflicting_assignment_excludes_all_addressees():
    """Конфликт источников: ни один возможный адресат не в доставляемом плане,
    оба множества сохранены (Q5 §D)."""
    ids, code = merge_assignment_sources(ID1, ID2)
    assert ids == frozenset() and code == "CONFLICTING_ASSIGNMENT"
    # свидетельства обоих источников не теряются — они в IdentitySet аргументах
    assert ID1.ids == frozenset({1}) and ID2.ids == frozenset({2})


def test_identityset_defaults():
    s = IdentitySet()
    assert s.ids == frozenset() and s.unresolved == () and s.present is False and s.complete is True
