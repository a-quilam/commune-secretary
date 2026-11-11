"""Публикация через outbox: сохраняемый снимок + повтор при сбое Telegram.

Ограничение (документируем): Telegram не даёт ровно-однократной доставки при
потере подтверждения — если отправка удалась, а отметка в БД не успела,
повтор может продублировать сообщение. Отметка sent пишется сразу после
успешного вызова API, окно дубля минимально.
"""

from __future__ import annotations

import logging

from .renderer import FinalDoc

log = logging.getLogger("secretary.publisher")

MAX_ATTEMPTS = 5


def enqueue_final(repo, session_id: int, doc: FinalDoc, protocol_message: dict | None = None) -> int | None:
    """Поставить итоговый документ в очередь. Идемпотентно: одна запись на сессию."""
    existing = [
        o
        for o in repo.outbox_by_session(session_id)
        if o["kind"] == "final_protocol" and o["status"] in ("pending", "sent")
    ]
    if existing:
        return int(existing[0]["id"])
    payload = {
        "text": doc.text,
        "filename": doc.filename,
        "is_long": doc.is_long,
        "kind": "final_protocol",
    }
    return repo.enqueue_outbox(session_id, "final_protocol", payload)


def enqueue_notice(repo, session_id: int, text: str, kind: str = "notice") -> int | None:
    """kind='reminder' — напоминание о протоколе; kind='notice' — уведомление об отсутствии."""
    existing = [
        o for o in repo.outbox_by_session(session_id) if o["kind"] == kind and o["status"] in ("pending", "sent")
    ]
    if existing:
        return int(existing[0]["id"])
    return repo.enqueue_outbox(session_id, kind, {"text": text, "kind": kind})


async def deliver_one(repo, api, row: dict, chat_id: int, thread_id: int | None, use_rich: str) -> bool:
    """Отправить один outbox-элемент. Возвращает True при подтверждённой доставке."""
    payload = row["payload"]
    kind = payload.get("kind") or row["kind"]
    from .tg.rich_adapter import publish as rich_publish

    text = payload.get("text") or ""
    document: bytes | None = None
    if kind == "final_protocol" and (payload.get("is_long") or len(text) > 4096):
        document = text.encode("utf-8")
    try:
        result = await rich_publish(
            api, chat_id, thread_id, text, document, use_rich, filename=payload.get("filename")
        )
    except Exception as exc:  # сеть/Telegram/неизвестное: остаётся pending для повтора
        log.warning("outbox #%s доставка не удалась: %s", row["id"], exc)
        repo.mark_outbox(int(row["id"]), "pending", error=str(exc))
        return False
    repo.mark_outbox(
        int(row["id"]),
        "sent",
        tg_message_id=result.message_id,
        error=result.note if result.fell_back else None,
    )
    repo.log("published", f"outbox={row['id']} method={result.sent_method} fell_back={result.fell_back} note={result.note}")
    return True


async def deliver_pending(repo, api, chat_id: int, thread_id: int | None, use_rich: str = "auto") -> int:
    """Отправить все ожидающие элементы. Ограничение попыток от вечного повтора."""
    sent = 0
    for row in repo.pending_outbox():
        if row["attempts"] >= MAX_ATTEMPTS:
            continue
        ok = await deliver_one(repo, api, row, chat_id, thread_id, use_rich)
        sent += 1 if ok else 0
    return sent
