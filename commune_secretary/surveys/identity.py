"""Определение ответственных и сопоставление с реестром (ТЗ §25.3–25.5, §26).

Источники: текстовый стикер «Ответственный» (основной) и assignedUserIds
(дополнительный). Правила конфликта источников — ТЗ §25.3 п.3–6. Автор
карточки и «Кто поднял вопрос?» не становятся исполнителями. Имена
нормализуются только безопасными способами; разделитель «+» — единственный
подтверждённый (ТЗ §25.4); соответствие — точное по нормализованной форме
и явным псевдонимам, без Левенштейна и смыслового угадывания (ТЗ §25.5).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

from commune_secretary.yougile.models import Task

from .models import AssigneeSource, IdentitySet, PersonRef, RecipientStatus
from .task_selection import STICKER_ASSIGNEE

ASSIGNEE_STICKER = STICKER_ASSIGNEE
WHO_RAISED_STICKER = "ffc60111-b5d0-4f03-b354-1721f00c89dd"  # «Кто поднял вопрос?»

ASSIGNEE_SPLITTERS = ("+",)  # подтверждённый разделитель (ТЗ §25.4)


def membership_state_enum(value: object):
    """Строгое приведение состояния к MembershipState (ТЗ Q5 §C).

    Отсутствующее/неизвестное значение НЕ становится active: возвращает None
    (= unknown), is_admitted для такой записи — False.
    """
    from commune_secretary.domain import MembershipState
    from commune_secretary.membership import MEMBERSHIP_STATES

    if value is None:
        return None
    if isinstance(value, MembershipState):
        return value
    v = str(getattr(value, "value", value)).strip().casefold()
    for st in MEMBERSHIP_STATES:
        if st.value == v:
            return st
    return None  # неизвестное состояние — не догадка


@dataclass
class MemberView:
    """Нормализованный вид участника реестра для допуска (ТЗ Q5 §C–E)."""

    tg_user_id: int | None
    display_name: str | None
    names: tuple[str, ...] = ()
    membership_state: object = None  # MembershipState | None (None = unknown)
    can_dm: bool | None = None  # None = unknown: нет сохранённого свидетельства

    def as_admission_member(self):
        """Объект для membership.is_admitted (саму функцию не менять, Q5 §E)."""
        from commune_secretary.domain import MembershipState

        class _M:
            pass

        obj = _M()
        obj.tg_user_id = self.tg_user_id
        obj.membership_state = (
            self.membership_state if isinstance(self.membership_state, MembershipState) else None
        )
        return obj


def build_name_index(
    members, explicit_aliases: Mapping[str, int] | None = None
) -> dict[str, set[int]]:
    """Имя -> множество tg id (ТЗ Q5 §D): не выбирается один победитель.

    Два разных имени одного человека объединяются по tg_user_id (в множестве
    один id); два человека с одинаковым именем — неоднозначность (два id).
    Псевдоним на отсутствующую запись участника не создаёт — отбрасывается.
    """
    index: dict[str, set[int]] = {}
    for m in members:
        tid = getattr(m, "tg_user_id", None)
        if tid is None:
            continue  # запись без ID — только диагностика несопоставленных
        names = [getattr(m, "display_name", None) or ""]
        names += [n for n in (getattr(m, "all_names", None) or []) if n]
        for n in names:
            key = normalize_name(n)
            if key:
                index.setdefault(key, set()).add(tid)
    known_ids = {tid for ids in index.values() for tid in ids}
    for alias, tid in (explicit_aliases or {}).items():
        key = normalize_name(alias)
        if key and tid in known_ids:
            index.setdefault(key, set()).add(tid)
    return index


def merge_assignment_sources(
    sticker: IdentitySet, native: IdentitySet
) -> tuple[frozenset[int], str]:
    """Слияние двух источников назначения (ТЗ Q5 §D).

    Возвращает (ids, code). Конфликт -> пустое множество: ни один из
    возможных адресатов карточки не попадает в доставляемый план; оба
    множества и неизвестные значения сохраняет вызывающий (модель плана).
    """
    if not sticker.complete or not native.complete:
        return frozenset(), "ASSIGNMENT_SOURCE_INCOMPLETE"
    if sticker.present and native.present:
        if sticker.unresolved or native.unresolved or sticker.ids != native.ids:
            return frozenset(), "CONFLICTING_ASSIGNMENT"
        if not sticker.ids:
            return frozenset(), "ASSIGNMENT_UNRESOLVED"
        return sticker.ids, "SOURCES_MATCH"
    if not sticker.present and not native.present:
        return frozenset(), "UNASSIGNED"
    only = sticker if sticker.present else native
    if only.unresolved:
        return only.ids, "PARTIAL_IDENTITY"
    return only.ids, "IDENTITY_RESOLVED"


def normalize_name(name: str) -> str:
    """Разрешённая нормализация (ТЗ §25.5): NFC, strip, схлопывание пробелов,
    регистронезависимое сравнение. Пунктуация/ё сохраняются — сопоставление
    точное; псевдонимы — только явно заданные."""
    s = unicodedata.normalize("NFC", name or "")
    s = s.strip()
    s = " ".join(s.split())
    return s.casefold()


def split_assignees(raw: str) -> list[str]:
    """Детерминированное разделение по подтверждённым разделителям.

    Многословные имена не разбиваются по пробелам; произвольные фразы
    не интерпретируются (ТЗ §25.4).
    """
    parts = [raw]
    for sep in ASSIGNEE_SPLITTERS:
        parts = [p for chunk in parts for p in chunk.split(sep)]
    return [p.strip() for p in parts if p.strip()]


class IdentityResolver:
    """Сопоставление имён с реестром участников (интерфейс чтения, ТЗ §26).

    roster: Mapping/объект с участниками, у которых доступны:
      tg_user_id, display_name, all_names (последовательность), membership_state
      ('active'|'pending'|'archived' — StrEnum MembershipState тоже подходит).
    Реестр может отсутствовать ({} / None) — тогда все имена остаются
    несопоставленными, опросы формируются как черновики (ТЗ §26.4).
    """

    def __init__(
        self,
        roster=None,
        aliases: Mapping[str, str] | None = None,
        yougile_user_map: Mapping[str, int] | None = None,
    ):
        # roster: последовательность участников либо Mapping tg_id -> member
        self.roster: list = self._flatten(roster)
        # aliases: нормализованное имя -> tg_user_id (явно настроенные)
        self.aliases = {normalize_name(k): v for k, v in (aliases or {}).items()}
        # карта yougile_user_id -> tg_user_id (п.3 §25.3, внешние данные;
        # заполняется из OWNER_ACTIONS.md экспорта, по умолчанию пуста)
        self.yougile_user_map: dict[str, object] = dict(yougile_user_map or {})

    @staticmethod
    def _flatten(roster) -> list:
        if roster is None:
            return []
        if isinstance(roster, Mapping):
            return list(roster.values())
        return list(roster)

    def resolve(self, raw_name: str) -> PersonRef:
        """Сопоставление одного имени (без выбора случайного кандидата).

        Статус — результат сопоставления личности. ``RESOLVED`` означает
        установленный устойчивый ID и **не** является правом рассылки:
        для совпавшего участника с неизвестным членством или ``can_dm``
        не True он остаётся ``RESOLVED`` (Q6 §4.2). Допуск к доставке
        решает строгий гейт ``SurveyPlanner._assignment_for_id``
        (``membership.is_admitted`` + ``can_dm``), а не этот статус.
        """
        ref = PersonRef(raw_name=raw_name)
        key = normalize_name(raw_name or "")
        if not key:
            ref.status = RecipientStatus.UNKNOWN_PERSON
            return ref
        candidates = []
        for m in self.roster:
            names = [getattr(m, "display_name", None) or ""]
            all_names = getattr(m, "all_names", []) or []
            if callable(all_names):
                all_names = all_names()
            names += [n for n in all_names if n]
            normed = {normalize_name(n) for n in names if n}
            if key in normed:
                candidates.append(m)
        if not candidates and key in self.aliases:
            tid = self.aliases[key]
            candidates = [m for m in self.roster if getattr(m, "tg_user_id", None) == tid]
        if not candidates:
            ref.status = RecipientStatus.NOT_REGISTERED
            return ref
        if len(candidates) > 1:
            ref.status = RecipientStatus.AMBIGUOUS_PERSON
            ref.candidates = [getattr(m, "display_name", "") or "" for m in candidates]
            return ref
        m = candidates[0]
        ref.member_tg_id = getattr(m, "tg_user_id", None)
        ref.member_display_name = getattr(m, "display_name", None) or raw_name
        state = getattr(m, "membership_state", None)
        state_val = getattr(state, "value", state)
        if ref.member_tg_id is None or (isinstance(ref.member_tg_id, int) and ref.member_tg_id < 0):
            ref.status = RecipientStatus.DM_UNAVAILABLE
            return ref
        if state_val in ("archived",):
            ref.status = RecipientStatus.NOT_ADMITTED
            return ref
        if state_val in ("pending",):
            ref.status = RecipientStatus.NOT_ADMITTED
            return ref
        ref.status = RecipientStatus.RESOLVED
        return ref

    def resolve_task(self, task: Task) -> AssigneeSource:
        """Собрать свидетельства назначения задачи (ТЗ §25.3).

        Стикер и assignedUserIds не смешиваются: собираются раздельно.
        П.3 §25.3: если наборы однозначно соответствуют — объединяются
        (конфликта нет); соответствие проверяется через карту
        yougile_user_id -> tg_user_id (внешние данные, см. OWNER_ACTIONS.md).
        Без карты любое совместное присутствие — конфликт с сохранением
        обоих наборов (честная неполнота, не выдумка).
        """
        src = AssigneeSource()
        sticker = task.sticker_value(ASSIGNEE_STICKER)
        if sticker:
            src.sticker_names = split_assignees(sticker)
        src.assigned_user_ids = list(task.assignee_user_ids)

        if src.sticker_names and src.assigned_user_ids:
            merged = self._try_merge_evidence(src)
            if not merged:
                src.conflict = True
                src.conflict_detail = (
                    "both sticker and assignedUserIds present; equivalence requires "
                    "yougile-user mapping (OWNER_ACTIONS.md)"
                )
        return src

    def _try_merge_evidence(self, src: AssigneeSource) -> bool:
        """П.3 §25.3: однозначное соответствие наборов — объединить.

        Условия (все обязательны): карта yougile_user_id -> tg_user_id задана;
        каждое имя стикера резолвится ровно в одного участника; каждый
        yougile_user_id есть в карте; множества tg_user_id совпадают.
        """
        if not self.yougile_user_map:
            return False
        member_ids_from_sticker: set = set()
        for name in src.sticker_names:
            ref = self.resolve(name)
            if ref.member_tg_id is None:
                return False  # неоднозначное/нерегистрированное имя — не однозначно
            member_ids_from_sticker.add(ref.member_tg_id)
        member_ids_from_uids: set = set()
        for uid in src.assigned_user_ids:
            tid = self.yougile_user_map.get(uid)
            if tid is None:
                return False  # uid вне карты — соответствие не установлено
            member_ids_from_uids.add(tid)
        if member_ids_from_sticker == member_ids_from_uids:
            src.conflict = False
            src.conflict_detail = "sticker and assignedUserIds match via yougile-user map (merged)"
            return True
        src.conflict_detail = (
            "sticker and assignedUserIds present and DO NOT match via yougile-user map"
        )
        return False


def collect_assignees(
    task: Task, resolver: IdentityResolver
) -> tuple[list[PersonRef], AssigneeSource]:
    """Полный сбор ответственных задачи (ТЗ §25.3, §25.4).

    Возвращает (список PersonRef, источники). Автор и «Кто поднял вопрос?»
    не используются (ТЗ §25.3 п.7–8).
    """
    src = resolver.resolve_task(task)
    refs: list[PersonRef] = []
    seen: set[str] = set()
    for name in src.sticker_names:
        key = normalize_name(name)
        if key in seen:
            continue
        seen.add(key)
        refs.append(resolver.resolve(name))
    for uid in src.assigned_user_ids:
        # стандартное назначение: сопоставление по tg_id невозможно без карты;
        # сохраняем как несопоставленное свидетельство с raw-именем None
        refs.append(
            PersonRef(
                raw_name=None,
                status=RecipientStatus.UNKNOWN_PERSON,
                candidates=[f"yougile_user:{uid}"],
            )
        )
    return refs, src
