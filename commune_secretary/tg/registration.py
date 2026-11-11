"""Регистрация участника по /start: upsert + проверка принадлежности целевому чату.

UX v2 §26 (закрытый список, B01/B03/B04):
- посторонний /start НЕ делает его коммунаром (INV-09): при включённом
  require_admin_approval он регистрируется как PENDING, а не ACTIVE;
- PENDING-запись, добавленная админом по username, привязывается к реальному
  Telegram ID, когда пользователь с этим username нажал /start, и переводится
  в ACTIVE;
- username не переносит запись к другому Telegram ID (§8.2, INV-10): если
  запись с таким tg_user_id уже есть — используется она, независимо от
  текущего username; если username занят PENDING-записью с синтетическим id —
  это признак предварительного добавления, запись привязывается.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..config import Settings
from ..domain import Member, MembershipState, normalize_username
from ..membership import is_synthetic_id
from ..storage import Repo
from .api import TelegramError

GROUP_STATUSES = ("member", "administrator", "creator")


def member_display(username: str | None) -> str:
    """«@username» для отображения; None -> пустая строка (B03, §8.2)."""
    if not username:
        return ""
    return username if username.startswith("@") else f"@{username}"


@dataclass
class RegisteredMember(Member):
    """Результат ensure_member: сам Member + флаг активации PENDING→ACTIVE.

    Наследует Member, чтобы прежние вызовы (трактующие результат как Member)
    работали без изменений; флаг активации — в поле activated.
    """

    activated: bool = False


async def ensure_member(
    repo: Repo,
    api,
    settings: Any,
    tg_user: dict,
    at: datetime,
    require_admin_approval: bool | None = None,
) -> RegisteredMember:
    """Upsert member по данным Telegram-пользователя (вызов при /start).

    display_name = "first_name last_name".strip() или username;
    name_variants = непустые [first_name, last_name, username];
    is_group_member — по getChatMember целевого чата; TelegramError не мешает
    регистрации (False). can_dm остаётся False — вызывающий код сам вызовет
    repo.set_member_dm_ok после успешной личной отправки.

    Семантика закрытого списка (UX v2 §26, INV-09):
    - settings может быть любым объектом; параметр require_admin_approval
      читается через getattr(settings, "require_admin_approval", False), либо
      из явного аргумента (приоритет). config.py не изменяется: пакет D /
      интеграция передают значение сами.
    - посторонний (нет записи по tg_user_id и username не найден среди
      pending) регистрируется как PENDING при require_admin_approval=True,
      иначе — прежнее поведение (ACTIVE).
    - PENDING-запись с синтетическим id и совпадающим username привязывается
      к реальному tg_user_id и переводится в ACTIVE.
    - при существующей записи с этим tg_user_id state принудительно не
      меняется, КРОМЕ перехода PENDING→ACTIVE (пользователь регистрируется).

    Возвращает RegisteredMember (подкласс Member) с полем activated=True, если
    состояние изменилось PENDING→ACTIVE либо новый пользователь стал ACTIVE.
    """
    user_id = int(tg_user["id"])
    username = tg_user.get("username") or None
    first = (tg_user.get("first_name") or "").strip()
    last = (tg_user.get("last_name") or "").strip()
    display = " ".join(p for p in (first, last) if p).strip() or username or f"id:{user_id}"
    variants = [p for p in (first, last, username) if p]

    if require_admin_approval is None:
        require_admin_approval = bool(getattr(settings, "require_admin_approval", False))

    # ПРИОРИТЕТ ID (§8.2, INV-10): запись с этим tg_user_id главнее username.
    existing = repo.get_member(user_id)
    by_username = repo.get_member_by_username(normalize_username(username) or "")
    pending_by_username = (
        by_username if by_username is not None and is_synthetic_id(by_username.tg_user_id) else None
    )

    # Привязка предварительной записи админа: username совпал, id синтетический.
    # Не путать с занятым username у ДРУГОГО реального id — тогда bind вернёт
    # None (запись чужая, §8.2) и пользователь останется посторонним.
    if pending_by_username is not None and existing is None:
        bound = repo.bind_member(pending_by_username, user_id, at)
        if bound is not None:
            repo.set_member_state(user_id, MembershipState.ACTIVE, at)
            repo.set_member_group_flag(user_id, await _check_group(api, settings, user_id))
            member = repo.get_member(user_id) or bound
            return RegisteredMember(**vars(member), activated=True)

    if existing:
        variants = list(dict.fromkeys([*existing.name_variants, *variants]))

    was_state = existing.membership_state if existing else None
    # Посторонний при включённом одобрении — PENDING, не ACTIVE (INV-09).
    if existing is None and pending_by_username is None and require_admin_approval:
        initial_state = MembershipState.PENDING
    else:
        initial_state = MembershipState.ACTIVE

    is_group_member = await _check_group(api, settings, user_id)

    member = Member(
        tg_user_id=user_id,
        display_name=display,
        username=username,
        name_variants=variants,
        is_group_member=is_group_member,
        can_dm=bool(existing.can_dm) if existing else False,
        registered_at=(existing.registered_at or at) if existing else at,
        updated_at=at,
        membership_state=initial_state,
    )
    repo.upsert_member(member, at)
    # upsert при конфликте не обновляет флаг группы и state — выставляем явно
    repo.set_member_group_flag(user_id, is_group_member)
    if was_state is MembershipState.PENDING:
        # пользователя добавили админом (по id) — /start завершает регистрацию
        repo.set_member_state(user_id, MembershipState.ACTIVE, at)
        member = repo.get_member(user_id) or member
        return RegisteredMember(**vars(member), activated=True)
    member = repo.get_member(user_id) or member
    return RegisteredMember(
        **vars(member),
        activated=existing is None and initial_state is MembershipState.ACTIVE,
    )


async def _check_group(api, settings: Settings, user_id: int) -> bool:
    """Принадлежность целевому чату; любая ошибка API -> False (не мешает регистрации)."""
    chat_id = settings.target_chat_id
    if chat_id is None:
        return False
    try:
        info = await api.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    return (info or {}).get("status") in GROUP_STATUSES
