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

from commune_secretary.yougile.models import Task

from .models import AssigneeSource, PersonRef, RecipientStatus
from .task_selection import STICKER_ASSIGNEE

ASSIGNEE_STICKER = STICKER_ASSIGNEE
WHO_RAISED_STICKER = "ffc60111-b5d0-4f03-b354-1721f00c89dd"  # «Кто поднял вопрос?»

ASSIGNEE_SPLITTERS = ("+",)  # подтверждённый разделитель (ТЗ §25.4)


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

    def __init__(self, roster=None, aliases: Mapping[str, str] | None = None):
        # roster: последовательность участников либо Mapping tg_id -> member
        self.roster: list = self._flatten(roster)
        # aliases: нормализованное имя -> tg_user_id (явно настроенные)
        self.aliases = {normalize_name(k): v for k, v in (aliases or {}).items()}

    @staticmethod
    def _flatten(roster) -> list:
        if roster is None:
            return []
        if isinstance(roster, Mapping):
            return list(roster.values())
        return list(roster)

    def resolve(self, raw_name: str) -> PersonRef:
        """Сопоставление одного имени (без выбора случайного кандидата)."""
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

        Стикер и assignedUserIds не смешиваются: собираются раздельно;
        конфликт — оба набора сохраняются + диагностика.
        """
        src = AssigneeSource()
        sticker = task.sticker_value(ASSIGNEE_STICKER)
        if sticker:
            src.sticker_names = split_assignees(sticker)
        src.assigned_user_ids = list(task.assignee_user_ids)

        if src.sticker_names and src.assigned_user_ids:
            # сопоставим ли наборы: имена через реестр к tg id? user ids YouGile
            # не обязаны совпадать с tg id; конфликт фиксируем структурно.
            # Совпадение подтверждается только при однозначном соответствии,
            # которое на этом этапе не может быть установлено без карты
            # yougile_user -> участник; поэтому фиксируем оба набора.
            src.conflict = True
            src.conflict_detail = "both sticker and assignedUserIds present; equivalence requires yougile-user mapping"
        return src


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
