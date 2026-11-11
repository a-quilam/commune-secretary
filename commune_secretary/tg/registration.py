"""Регистрация участника по /start: upsert + проверка принадлежности целевому чату."""

from __future__ import annotations

from datetime import datetime

from ..config import Settings
from ..domain import Member
from ..storage import Repo
from .api import TelegramError

GROUP_STATUSES = ("member", "administrator", "creator")


async def ensure_member(
    repo: Repo, api, settings: Settings, tg_user: dict, at: datetime
) -> Member:
    """Upsert member по данным Telegram-пользователя (вызов при /start).

    display_name = "first_name last_name".strip() или username;
    name_variants = непустые [first_name, last_name, username];
    is_group_member — по getChatMember целевого чата; TelegramError не мешает
    регистрации (False). can_dm остаётся False — вызывающий код сам вызовет
    repo.set_member_dm_ok после успешной личной отправки.
    """
    user_id = int(tg_user["id"])
    username = tg_user.get("username") or None
    first = (tg_user.get("first_name") or "").strip()
    last = (tg_user.get("last_name") or "").strip()
    display = " ".join(p for p in (first, last) if p).strip() or username or f"id:{user_id}"
    variants = [p for p in (first, last, username) if p]

    existing = repo.get_member(user_id)
    if existing:
        variants = list(dict.fromkeys([*existing.name_variants, *variants]))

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
    )
    repo.upsert_member(member, at)
    # upsert при конфликте не обновляет флаг группы — выставляем явно
    repo.set_member_group_flag(user_id, is_group_member)
    return repo.get_member(user_id) or member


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
