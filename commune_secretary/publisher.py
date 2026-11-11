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


def enqueue_final(
    repo, session_id: int, doc: FinalDoc, protocol_message: dict | None = None
) -> int | None:
    """Поставить итоговый документ в очередь. Идемпотентно: одна запись на сессию.

    Записи 'sent' (уже в Telegram) и 'pending' (ещё не доставлен) блокируют
    создание новой. 'failed' НЕ блокирует: повторная постановка даёт шанс
    доставить протокол после починки (дедуп не теряет документ).
    Координаты доставки (chat_id/thread_id) — в payload: тестовая сессия
    публикуется в тестовый чат, обычная — в основной.
    """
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


def enqueue_notice(
    repo, session_id: int, text: str, kind: str = "notice", chat_id: int | None = None
) -> int | None:
    """kind='reminder' — напоминание о протоколе; kind='notice' — уведомление.

    Дедуп по (session, kind, текст): разные уведомления одной сессии не
    затирают друг друга, но повторный вызов с тем же текстом не создаёт дубль.
    Записи в статусе 'failed' повтору не мешают. chat_id в payload —
    адрес доставки для нестандартных (тестовых) сессий.
    """
    existing = [
        o
        for o in repo.outbox_by_session(session_id)
        if o["kind"] == kind
        and o["status"] in ("pending", "sent")
        and (o["payload"].get("text") or "") == text
    ]
    if existing:
        return int(existing[0]["id"])
    payload = {"text": text, "kind": kind}
    if chat_id is not None:
        payload["chat_id"] = chat_id
    return repo.enqueue_outbox(session_id, kind, payload)


async def deliver_one(
    repo, api, row: dict, chat_id: int, thread_id: int | None, use_rich: str
) -> bool:
    """Отправить один outbox-элемент. Возвращает True при подтверждённой доставке.

    Координаты доставки можно переопределить в payload (chat_id/thread_id):
    тестовые сессии публикуются в тестовый чат, а не в основной.
    """
    payload = row["payload"]
    kind = payload.get("kind") or row["kind"]
    chat_id = int(payload.get("chat_id") or chat_id)
    thread_id = payload.get("thread_id", thread_id)
    if thread_id is not None:
        thread_id = int(thread_id)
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
        _mark_attempt(repo, row, "pending", str(exc))
        return False
    try:
        repo.mark_outbox(
            int(row["id"]),
            "sent",
            tg_message_id=result.message_id,
            error=result.note if result.fell_back else None,
        )
    except Exception as exc:
        # отправка удалась, отметка не успела: at-least-once, повтор может продублировать
        log.error("outbox #%s отправлен, но отметка в БД не удалась: %s", row["id"], exc)
        return False
    repo.log(
        "published",
        f"outbox={row['id']} method={result.sent_method} fell_back={result.fell_back} note={result.note}",
    )
    return True


def _mark_attempt(repo, row: dict, status: str, error: str) -> None:
    """Отметка неудачи; исчерпание попыток -> терминальный failed + журнал."""
    attempts = int(row.get("attempts") or 0) + 1
    status2 = "failed" if (status == "pending" and attempts >= MAX_ATTEMPTS) else status
    try:
        repo.mark_outbox(int(row["id"]), status2, error=error)
    except Exception:
        log.exception("outbox #%s отметка %s не удалась", row["id"], status2)
        return
    if status2 == "failed":
        repo.log("publish_failed", f"outbox={row['id']} attempts={attempts} error={error}")
        log.error("outbox #%s исчерпаны попытки (%s): помечен failed", row["id"], error)


async def deliver_pending(
    repo, api, chat_id: int, thread_id: int | None, use_rich: str = "auto"
) -> int:
    """Отправить все ожидающие элементы. Ограничение попыток от вечного повтора."""
    sent = 0
    for row in repo.pending_outbox():
        if row["attempts"] >= MAX_ATTEMPTS:
            if row["status"] == "pending":
                _mark_attempt(repo, row, "failed", "превышено число попыток")
            continue
        ok = await deliver_one(repo, api, row, chat_id, thread_id, use_rich)
        sent += 1 if ok else 0
    return sent
