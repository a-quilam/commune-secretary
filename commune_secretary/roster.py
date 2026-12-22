"""Сервисы членства (пакет B): добавление/архивирование участников (UX v2 §26–27).

Чистые async-функции над Repo: без Telegram и сети. Вызываются контроллером
(пакет C) и планировщиком (пакет D). Результаты — понятные значения, в
штатных ситуациях исключения не бросаются.
"""

from __future__ import annotations

import re
from typing import Any

from .domain import Member, MembershipState, normalize_username
from .membership import is_synthetic_id

# Эталон синтаксиса Telegram-username (документируется как эталон проекта):
# 5–32 символа по правилам Telegram, фактически допускаем 4–32 (регулярка ниже —
# 4..32: буква/подчёркивание в начале, затем буквы/цифры/подчёркивание).
# Первым символом цифра быть не может. Используется при добавлении админом
# (UI-15) и при вводе username в распознавании (UI-17, §29.3).
USERNAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{3,31}$")


def valid_username(raw: str | None) -> str | None:
    """Нормализованный username, если синтаксис корректен; иначе None.

    Считает «корректным» то, что прошло USERNAME_RE (4–32 символа, буквы,
    цифры, подчёркивание, не начинается с цифры). None/пустое -> None.
    """
    norm = normalize_username(raw)
    if not norm or not USERNAME_RE.match(norm):
        return None
    return norm


def _settings_flag(settings: Any, name: str, default: bool = False) -> bool:
    """Прочитать булев флаг из settings без импорта config (getattr-контракт)."""
    return bool(getattr(settings, name, default) if settings is not None else default)


async def add_member_by_username(
    repo, settings: Any, clock, username: str
) -> tuple[Member | None, str]:
    """UI-15 (§26): добавить участника по username. Возвращает (member, код).

    Коды результата:
    - "bad_format" — синтаксис username неверен (участник не создан);
    - "exists"     — участник с этим username уже есть (ACTIVE/PENDING с
      синтетическим id или ранее известный реальный id, ARCHIVED включительно):
      дубликат НЕ создаётся (M21), возвращается существующая запись;
    - "created"    — создана PENDING-запись с синтетическим id.

    settings используется только через getattr (require_admin_approval и т.п.);
    config.py не изменяется.
    """
    norm = valid_username(username)
    if norm is None:
        return None, "bad_format"
    existing = repo.get_member_by_username(norm)
    if existing is not None:
        # Любая существующая запись с этим username: активная, ожидающая или
        # архивная с реальным id — не дублируем (M21, §26). Синтетические
        # PENDING-записи тоже считаются существующими (ожидание регистрации).
        return existing, "exists"
    created: list[bool] = []
    member = repo.create_pending_member(norm, norm, clock.now(), created_flag=created)
    # Честный результат гонки (ТЗ B5): при параллельном добавлении того же
    # username запись могла быть создана другим вызовом — тогда это "exists".
    return member, ("created" if (created and created[-1]) else "exists")


async def archive_member(repo, clock, user_id: int) -> bool:
    """Архивирование (§27, B-уровень): set_member_state(ARCHIVED).

    Запрет архивировать самого админа и синтетические записи проверяет
    вызывающий (controller), здесь защитная проверка id>0. Повторный вызов
    для уже архивного участника возвращает False (нет перехода).
    """
    if user_id <= 0:
        return False
    member = repo.get_member(user_id)
    if member is None or member.membership_state is MembershipState.ARCHIVED:
        return False
    repo.set_member_state(user_id, MembershipState.ARCHIVED, clock.now())
    return True


async def restore_member(repo, clock, user_id: int, admin_id: int | None = None) -> bool:
    """Восстановление из архива: отклонённая PENDING возвращается в PENDING.

    Обычный архивный участник возвращается в ACTIVE как раньше. Восстановление
    отклонённой заявки не должно автоматически выдавать допуск.
    """
    if user_id <= 0 or is_synthetic_id(user_id):
        return False
    member = repo.get_member(user_id)
    if member is None or member.membership_state is MembershipState.ACTIVE:
        return False
    if member.membership_state is MembershipState.ARCHIVED and repo.get_member_decision(user_id) == "rejected_pending":
        actor = int(admin_id or 0) or (getattr(clock, "admin_id", 0) or 0)
        return repo.restore_rejected_member(user_id, actor, clock.now())
    repo.set_member_state(user_id, MembershipState.ACTIVE, clock.now())
    return True


def _by_username_key(m: Member) -> str:
    """Ключ сортировки админ-списков: username без @, None в конец."""
    return (m.username or "").lower() if m.username else "\uffff"


def list_for_admin(repo) -> list[Member]:
    """ACTIVE-участники для UI-13, сортировка по нормализованному username
    (None в конец)."""
    return sorted(
        repo.list_members(MembershipState.ACTIVE),
        key=_by_username_key,
    )


def list_archived(repo) -> list[Member]:
    """ARCHIVED-участники для UI-16, сортировка по username (None в конец)."""
    return sorted(
        repo.list_members(MembershipState.ARCHIVED),
        key=_by_username_key,
    )


def list_pending_registered(repo) -> list[Member]:
    """PENDING-участники с РЕАЛЬНЫМ Telegram ID: прошли /start, ждут допуска.

    Только такие записи может допустить суперадмин (синтетические PENDING,
    добавленные по username, допускаются автоматически при /start по username).
    Сортировка — по отображаемому имени.
    """
    return sorted(
        (m for m in repo.list_members(MembershipState.PENDING) if not is_synthetic_id(m.tg_user_id)),
        key=lambda m: (m.display_name or "").lower(),
    )


async def admit_member(repo, clock, user_id: int) -> bool:
    """Допуск участника суперадмином: PENDING → ACTIVE (единственный путь к допуску).

    Отказ/невозможность (нет записи, синтетический id, состояние не PENDING —
    в том числе ACTIVE и ARCHIVED) — False. Перевод из архива — только явное
    действие «восстановить» (restore_member), не допуск.
    """
    if user_id <= 0 or is_synthetic_id(user_id):
        return False
    member = repo.get_member(user_id)
    if member is None or member.membership_state is not MembershipState.PENDING:
        return False
    repo.set_member_state(user_id, MembershipState.ACTIVE, clock.now())
    return True
