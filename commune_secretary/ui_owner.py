"""Единый канонический владелец интерактивного экрана в личном чате (0.2.2).

Все контуры (legacy, YouGile-опросы, напоминания, whois, reissue) адресуют
физическое сообщение через ui_ownership. Старые известные экраны при смене
владения теряют клавиатуру; история переписки не удаляется без нужды.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

log = logging.getLogger(__name__)


def owner(repo, user_id: int) -> dict | None:
    return repo.get_ui_owner(int(user_id))


def claim(repo, user_id: int, message_id: int | None, kind: str = "legacy:main") -> int | None:
    if not message_id or int(message_id) <= 0:
        return None
    return repo.claim_ui_owner(int(user_id), int(user_id), int(message_id), kind)


def _known_from_tables(repo, user_id: int) -> list[int]:
    ids: list[int] = []
    row = repo.conn.execute(
        "SELECT message_id FROM ui_state WHERE user_id=? AND message_id IS NOT NULL",
        (int(user_id),),
    ).fetchone()
    if row and row["message_id"]:
        ids.append(int(row["message_id"]))
    row = repo.conn.execute(
        "SELECT message_id FROM ui_ownership WHERE user_id=? AND message_id IS NOT NULL",
        (int(user_id),),
    ).fetchone()
    if row and row["message_id"]:
        ids.append(int(row["message_id"]))
    try:
        rows = repo.conn.execute(
            "SELECT message_id, active_message_id FROM yougile_polls"
            " WHERE tg_user_id=? ORDER BY updated_at DESC",
            (int(user_id),),
        ).fetchall()
        for r in rows:
            for key in ("message_id", "active_message_id"):
                try:
                    value = r[key]
                except (IndexError, KeyError):
                    value = None
                if value:
                    ids.append(int(value))
    except Exception:
        pass
    try:
        rows = repo.conn.execute(
            "SELECT message_id FROM yougile_ui_screens WHERE tg_user_id=? AND message_id IS NOT NULL",
            (int(user_id),),
        ).fetchall()
        ids.extend(int(r["message_id"]) for r in rows if r["message_id"])
    except Exception:
        pass
    try:
        rows = repo.conn.execute(
            "SELECT message_id FROM yougile_delivery WHERE tg_user_id=? AND message_id IS NOT NULL",
            (int(user_id),),
        ).fetchall()
        ids.extend(int(r["message_id"]) for r in rows if r["message_id"])
    except Exception:
        pass
    return ids


def known_message_ids(repo, user_id: int, exclude: int | None = None) -> list[int]:
    seen: list[int] = []
    for mid in _known_from_tables(repo, user_id):
        if mid and mid > 0 and mid != exclude and mid not in seen:
            seen.append(mid)
    return seen


def is_current(repo, user_id: int, message_id: int | None, *, bootstrap: bool = True) -> bool:
    """Проверить канонический message_id. Без bootstrap произвольный ID отклоняется."""
    if message_id is None:
        return False
    row = owner(repo, user_id)
    if row is not None and row.get("message_id"):
        return int(row["message_id"]) == int(message_id)
    if not bootstrap:
        return False
    # Безопасный bootstrap для существующих пользователей до миграции:
    # только если в известных таблицах есть ровно один актуальный кандидат.
    known = _known_from_tables(repo, user_id)
    unique = sorted(set(known))
    if not unique:
        return False
    if int(message_id) not in unique:
        return False
    # Выбираем самый вероятный текущий ID: приоритет у последнего известного
    # pilot-экрана/опроса по updated_at, иначе legacy ui_state.
    candidate: int | None = None
    kind = "legacy:main"
    try:
        row = repo.conn.execute(
            "SELECT COALESCE(active_message_id, message_id) AS mid FROM yougile_polls"
            " WHERE tg_user_id=? AND COALESCE(active_message_id, message_id) IS NOT NULL"
            " ORDER BY updated_at DESC LIMIT 1",
            (int(user_id),),
        ).fetchone()
        if row and row["mid"]:
            candidate = int(row["mid"])
            kind = "yougile:bootstrap"
    except Exception:
        candidate = None
    if candidate is None:
        row = repo.conn.execute(
            "SELECT message_id FROM ui_state WHERE user_id=? AND message_id IS NOT NULL",
            (int(user_id),),
        ).fetchone()
        if row and row["message_id"]:
            candidate = int(row["message_id"])
    if candidate is not None and candidate == int(message_id):
        claim(repo, user_id, candidate, kind)
        return True
    return False


async def retire(api, user_id: int, message_ids: Iterable[int], current: int | None = None) -> None:
    """Погасить клавиатуры старых известных экранов, сохраняя историю чата.

    История не удаляется: снимается только inline-клавиатура через
    editMessageReplyMarkup. Если Telegram не даёт отредактировать сообщение,
    его старые callbacks всё равно отвергаются проверкой владельца экрана.
    """
    for mid in message_ids:
        if not mid or int(mid) <= 0 or (current and int(mid) == int(current)):
            continue
        try:
            edit_kb = getattr(api, "edit_message_reply_markup", None)
            if edit_kb is not None:
                await edit_kb(int(user_id), int(mid), None)
        except Exception:
            log.info("старый экран %s не отредактирован", mid)


async def switch_owner(
    api,
    repo,
    user_id: int,
    new_message_id: int,
    kind: str,
    *,
    exclude: list[int] | None = None,
) -> None:
    old_ids = known_message_ids(repo, user_id, exclude=int(new_message_id))
    if exclude:
        old_ids = [m for m in old_ids if m not in exclude]
    claim(repo, user_id, new_message_id, kind)
    if old_ids:
        await retire(api, user_id, old_ids, current=int(new_message_id))
