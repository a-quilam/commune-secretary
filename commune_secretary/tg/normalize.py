"""Нормализация Telegram update -> типизированное представление. Без сети."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from ..domain import SourceMessage, TextBlock

UPDATE_KINDS = ("message", "edited_message", "callback_query")

RAW_LIMIT = 20000  # defensive-хранение: сырьё урезается до этой длины
_RAW_DROP_KEYS = ("document", "photo", "animation", "video", "audio", "voice", "sticker")


def parse_update(update: dict) -> tuple[str, Any]:
    """Классифицировать update: ("message"|"edited_message"|"callback_query", dict) | ("unknown", None)."""
    for kind in UPDATE_KINDS:
        if kind in update:
            return kind, update[kind]
    return "unknown", None


def _from_ts(ts: Any) -> datetime:
    """Unixtime -> aware-UTC datetime; отсутствие/ноль -> эпоха (безопасно)."""
    return datetime.fromtimestamp(int(ts or 0), tz=UTC)


def _user_name(frm: dict) -> str | None:
    parts = [frm.get("first_name"), frm.get("last_name")]
    name = " ".join(p for p in parts if p).strip()
    return name or frm.get("username") or None


def _blocks_of(msg: dict) -> list[TextBlock]:
    rich = msg.get("rich_message")
    if isinstance(rich, dict) and rich.get("blocks"):
        out = []
        for b in rich["blocks"]:
            if not isinstance(b, dict):
                continue
            entities = b.get("entities") or b.get("format") or None
            out.append(
                TextBlock(
                    text=b.get("text") or "",
                    kind=b.get("type") or "text",
                    entities_json=json.dumps(entities, ensure_ascii=False),
                )
            )
        return out
    text = msg.get("text")
    if text is None:
        text = msg.get("caption")
    if text is None:
        return []
    entities = msg.get("entities")
    return [
        TextBlock(
            text=text,
            kind="text",
            entities_json=json.dumps(entities, ensure_ascii=False) if entities else None,
        )
    ]


def _raw_json(msg: dict) -> str:
    """Усечённое сообщение без файловых данных — для полей вне модели (rich_message и т.п.)."""
    slim = {k: v for k, v in msg.items() if k not in _RAW_DROP_KEYS}
    raw = json.dumps(slim, ensure_ascii=False, default=str)
    return raw[:RAW_LIMIT]


def message_kind(msg: dict) -> str:
    if "text" in msg:
        return "text"
    if "document" in msg:
        return "document"
    if "rich_message" in msg:
        return "rich"
    if "photo" in msg and msg.get("caption"):
        return "photo"
    return "unknown"


def message_to_source(msg: dict, bot_id: int) -> SourceMessage:
    """Telegram message -> SourceMessage. Отсутствующие ключи -> None/[] безопасно.

    edited всегда False — флаг ставит вызывающий по типу update.
    """
    frm = msg.get("from") or {}
    doc = msg.get("document") or {}
    return SourceMessage(
        chat_id=(msg.get("chat") or {}).get("id"),
        message_id=msg.get("message_id"),
        thread_id=msg.get("message_thread_id"),
        user_id=frm.get("id"),
        user_name=_user_name(frm),
        is_bot=bool(frm.get("is_bot") or msg.get("via_bot")),
        date=_from_ts(msg.get("date")),
        edited=False,
        edit_date=_from_ts(msg["edit_date"]) if msg.get("edit_date") else None,
        kind=message_kind(msg),
        text=msg.get("text") if msg.get("text") is not None else msg.get("caption"),
        blocks=_blocks_of(msg),
        doc_name=doc.get("file_name"),
        doc_text=None,  # файл качает вызывающий
        raw_json=_raw_json(msg),
    )
