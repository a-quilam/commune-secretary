"""Типы и хелперы членства (пакет A). Только данные, без бизнес-логики.

Ничего не знает о Telegram, расписании и UI. Используется пакетами B/C/D
для работы с состояниями членства и нормализацией username.
"""

from __future__ import annotations

from commune_secretary.domain import MembershipState, normalize_username

__all__ = [
    "MembershipState",
    "MEMBERSHIP_STATES",
    "can_receive_polls",
    "can_be_assignee",
    "is_synthetic_id",
    "is_admitted",
    "normalize_username",
]

MEMBERSHIP_STATES: tuple[MembershipState, ...] = (
    MembershipState.ACTIVE,
    MembershipState.PENDING,
    MembershipState.ARCHIVED,
)


def can_receive_polls(state: MembershipState) -> bool:
    """Участник получает личные опросы? (UX v2 §8.1)

    ACTIVE — да; PENDING ждёт привязки Telegram ID; ARCHIVED исключён.
    """
    return state is MembershipState.ACTIVE


def can_be_assignee(state: MembershipState) -> bool:
    """Участник — кандидат автоматического назначения/распознавания? (§28)"""
    return state is MembershipState.ACTIVE


def is_synthetic_id(tg_user_id: int) -> bool:
    """Синтетический отрицательный id PENDING-записи (create_pending_member)."""
    return tg_user_id < 0


def is_admitted(member: object | None, admin_id: int | None = None) -> bool:
    """ЕДИНЫЙ источник допуска к рабочим функциям бота (P0-авторизация).

    Допущен, если запись существует с реальным Telegram ID и либо имеет
    membership_state == ACTIVE (добавлен суперадмином через меню), либо это
    сам суперадмин (admin_id): суперадмин сохраняет управление даже при
    ошибочной конфигурации/состоянии своей записи.

    Регистрация сама по себе допуска НЕ даёт: PENDING/ARCHIVED и синтетические
    записи отсекаются. Проверяется числовой Telegram ID (tg_user_id), не username.
    """
    if member is None:
        return False
    uid = getattr(member, "tg_user_id", None)
    if uid is None or uid < 0:
        return False
    if admin_id is not None and uid == admin_id:
        return True
    return getattr(member, "membership_state", None) is MembershipState.ACTIVE

