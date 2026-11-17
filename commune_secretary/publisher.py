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
    repo,
    session_id: int,
    doc: FinalDoc,
    protocol_message: dict | None = None,
    use_rich: str = "auto",
    chat_id: int | None = None,
    thread_id: int | None = None,
) -> int | None:
    """Поставить итоговый документ в очередь. Идемпотентно: одна запись на сессию.

    Записи 'sent' (уже в Telegram) и 'pending' (ещё не доставлен) блокируют
    создание новой. 'failed' НЕ блокирует: повторная постановка даёт шанс
    доставить протокол после починки (дедуп не теряет документ).
    Координаты доставки (chat_id/thread_id) — в payload: тестовая сессия
    публикуется в тестовый чат, обычная — в основной. Если координаты НЕ
    переданы, deliver_one подставит переданные ему (обычный цикл). Тестовая
    сессия обязана передавать их явно: иначе при сбое доставки запись осталась
    бы pending без адреса и повтор ушёл бы в ОСНОВНОЙ чат (flush_outbox).

    use_rich in (on, auto) и длинный документ (is_long > 4096): ставится
    НЕСКОЛЬКИМИ записями kind="final_protocol_part" (part_no/total) —
    rich-публикация по частям, каждая часть доставляется и повторяется
    независимо: сбой одной части не дублирует уже отправленные. Полный
    архивный TXT — в payload последней части.
    use_rich="off" или короткий документ: одна kind="final_protocol"
    (прежний контракт: sendMessage/sendDocument).
    """
    existing = [
        o
        for o in repo.outbox_by_session(session_id)
        if o["kind"] in ("final_protocol", "final_protocol_part")
        and o["status"] in ("pending", "sent")
    ]
    if existing:
        return int(existing[0]["id"])
    address: dict = {}
    if chat_id is not None:
        address["chat_id"] = chat_id
    if thread_id is not None:
        address["thread_id"] = thread_id
    base_payload = {
        "text": doc.text,
        "filename": doc.filename,
        "is_long": doc.is_long,
        "kind": "final_protocol",
        **address,
    }
    if doc.source_text:
        base_payload["source_text"] = doc.source_text
        base_payload["source_filename"] = doc.source_filename or "protocol_source.txt"
    if not doc.is_long or use_rich == "off":
        return repo.enqueue_outbox(session_id, "final_protocol", base_payload)
    # длинный протокол: заранее делим на rich-части — по одной outbox-записи;
    # полный архивный TXT СВОДКИ и дословный ИСХОДНИК — в payload ПОСЛЕДНЕЙ
    # части (уйдут после доставки последней части, один раз; сбой файлов не
    # теряет публикацию)
    from .tg.rich_adapter import (
        build_protocol_blocks,
        flat_text_of,
        split_protocol_blocks,
        with_page_marks,
    )

    parts = with_page_marks(split_protocol_blocks(build_protocol_blocks(doc.text)))
    part_rows: list[int] = []
    total = len(parts)
    for no, part in enumerate(parts, start=1):
        payload = {
            "text": flat_text_of(part),
            "filename": doc.filename,
            "is_long": True,
            "kind": "final_protocol_part",
            "part_no": no,
            "total": total,
            **address,
        }
        if no == total:
            payload["full_text"] = doc.text  # архивный TXT сводки при последней части
            if doc.source_text:
                payload["source_text"] = doc.source_text
                payload["source_filename"] = doc.source_filename or "protocol_source.txt"
        part_rows.append(repo.enqueue_outbox(session_id, "final_protocol_part", payload))
    return part_rows[0] if part_rows else None


# Виды записей ручного протокола (ТЗ D5): тот же длинный механизм, что и у
# итоговой сводки, но отдельные kind — иначе дедуп enqueue_final и ручная
# публикация затирали бы друг друга.
REPORT_KIND = "manual_report"
REPORT_PART_KIND = "manual_report_part"
FINAL_KINDS = ("final_protocol", "final_protocol_part")
REPORT_KINDS = (REPORT_KIND, REPORT_PART_KIND)
PROTOCOL_KINDS = FINAL_KINDS + REPORT_KINDS


def enqueue_report(
    repo,
    session_id: int,
    doc: FinalDoc,
    *,
    content_hash: str,
    version: int,
    prev_message_id: int | None = None,
    use_rich: str = "auto",
    chat_id: int | None = None,
    thread_id: int | None = None,
) -> int | None:
    """Поставить ручной протокол (ТЗ D4/D5) в outbox.

    Идемпотентно по content_hash: повторная публикация ИДЕНТИЧНОГО содержимого
    (в т.ч. после сбоя доставки) не создаёт второе сообщение. Изменённое
    содержимое — новая версия (version/prev_message_id попадают в payload).
    Длинный документ делится тем же механизмом, что и итоговая сводка.
    """
    for o in repo.outbox_by_session(session_id):
        if (
            o["kind"] in REPORT_KINDS
            and o["status"] in ("pending", "sent")
            and (o["payload"].get("content_hash") or "") == content_hash
        ):
            return int(o["id"])
    address: dict = {}
    if chat_id is not None:
        address["chat_id"] = chat_id
    if thread_id is not None:
        address["thread_id"] = thread_id
    base = {
        "text": doc.text,
        "filename": doc.filename,
        "is_long": doc.is_long,
        "kind": REPORT_KIND,
        "content_hash": content_hash,
        "version": version,
        "prev_message_id": prev_message_id,
        **address,
    }
    if not doc.is_long or use_rich == "off":
        return repo.enqueue_outbox(session_id, REPORT_KIND, base)
    from .tg.rich_adapter import (
        build_protocol_blocks,
        flat_text_of,
        split_protocol_blocks,
        with_page_marks,
    )

    parts = with_page_marks(split_protocol_blocks(build_protocol_blocks(doc.text)))
    part_rows: list[int] = []
    total = len(parts)
    for no, part in enumerate(parts, start=1):
        payload = {
            "text": flat_text_of(part),
            "filename": doc.filename,
            "is_long": True,
            "kind": REPORT_PART_KIND,
            "content_hash": content_hash,
            "version": version,
            "prev_message_id": prev_message_id,
            "part_no": no,
            "total": total,
            **address,
        }
        if no == total:
            payload["full_text"] = doc.text
        part_rows.append(repo.enqueue_outbox(session_id, REPORT_PART_KIND, payload))
    return part_rows[0] if part_rows else None


def enqueue_notice(
    repo,
    session_id: int,
    text: str,
    kind: str = "notice",
    chat_id: int | None = None,
    thread_id: int | None = None,
) -> int | None:
    """kind='reminder' — напоминание о протоколе; kind='notice' — уведомление.

    Дедуп по (session, kind, текст): разные уведомления одной сессии не
    затирают друг друга, но повторный вызов с тем же текстом не создаёт дубль.
    Записи в статусе 'failed' повтору не мешают. chat_id/thread_id в payload —
    адрес доставки для нестандартных (тестовых) сессий: координаты из payload
    переопределяют переданные в deliver_one.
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
    if thread_id is not None:
        payload["thread_id"] = thread_id
    return repo.enqueue_outbox(session_id, kind, payload)


def _last_part_caption(payload: dict) -> str:
    """Подпись архивного файла при многочастной публикации."""
    if int(payload.get("total") or 0) > 1:
        return f"Протокол: часть {payload.get('part_no')}/{payload.get('total')} + полный файл"
    return "Протокол сессии"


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
    from .tg.rich_adapter import RichPublishError
    from .tg.rich_adapter import fallback_publish as rich_fallback
    from .tg.rich_adapter import publish as rich_publish

    text = payload.get("text") or ""
    is_part = kind in ("final_protocol_part", "manual_report_part")
    full_text = payload.get("full_text")
    # Архивный файл ПОЛНОЙ сводки: у одиночной записи — сам текст, у последней
    # части — full_text. На успешном rich-пути частей файл отправляется ниже;
    # в fallback он — единственный носитель полного текста (не теряется).
    archive_bytes: bytes | None = None
    if kind in ("final_protocol", "manual_report") and (
        payload.get("is_long") or len(text) > 4096
    ):
        archive_bytes = text.encode("utf-8")
    elif is_part and full_text:
        archive_bytes = full_text.encode("utf-8")
    try:
        result = await rich_publish(
            api,
            chat_id,
            thread_id,
            text,
            None if is_part else archive_bytes,
            use_rich,
            filename=payload.get("filename"),
            is_final_protocol=kind in ("final_protocol", "final_protocol_part", "manual_report", "manual_report_part"),
            part_ready=is_part,
        )
    except RichPublishError as exc:
        # use_rich="on": rich-формат недоступен. НЕ теряем документ навсегда:
        # доставляем обычным путём (sendDocument/sendMessage) с журналированием
        # отката — иначе живой дефект 16.11.2026 (часть 1/3 -> failed) повторяется.
        log.warning("outbox #%s rich-публикация недоступна, откат: %s", row["id"], exc)
        repo.log("publish_rich_unavailable", f"outbox={row['id']} error={exc}")
        fallback_doc = archive_bytes
        try:
            result = await rich_fallback(
                api,
                chat_id,
                thread_id,
                text,
                fallback_doc,
                f"rich недоступен: {exc}",
                filename=payload.get("filename"),
            )
        except Exception as exc2:  # сеть/Telegram: остаётся pending для повтора
            log.warning("outbox #%s откат тоже не удался: %s", row["id"], exc2)
            _mark_attempt(repo, row, "pending", str(exc2))
            return False
    except Exception as exc:  # сеть/Telegram/неизвестное: остаётся pending для повтора
        log.warning("outbox #%s доставка не удалась: %s", row["id"], exc)
        _mark_attempt(repo, row, "pending", str(exc))
        return False
    # После успешной rich-доставки последней части прикладываем файлами:
    # (1) архивный TXT полной СВОДКИ, (2) дословный ИСХОДНИК недельного корпуса.
    if is_part and payload.get("full_text") and not result.fell_back:
        try:
            await api.send_document(
                chat_id,
                payload["full_text"].encode("utf-8"),
                filename=payload.get("filename") or "protocol.txt",
                caption=_last_part_caption(payload),
                message_thread_id=thread_id,
            )
        except Exception as exc:
            # файл не архивный критерий: rich-публикация доставлена, сбой журналируем
            log.warning("outbox #%s архивный файл не отправлен: %s", row["id"], exc)
            repo.log("publish_archive_failed", f"outbox={row['id']} error={exc!r}")
    # Дословный ИСХОДНИК недельного корпуса — отдельным файлом при ЛЮБОМ
    # способе доставки сводки (rich или откат): иначе живой дефект 16.11.2026
    # (сбой rich -> файл-исходник молча теряется) воспроизводится.
    if payload.get("source_text"):
        try:
            await api.send_document(
                chat_id,
                payload["source_text"].encode("utf-8"),
                filename=payload.get("source_filename") or "protocol_source.txt",
                caption="Исходный недельный протокол (дословно, без изменений)",
                message_thread_id=thread_id,
            )
        except Exception as exc:
            log.warning("outbox #%s исходник не отправлен: %s", row["id"], exc)
            repo.log("publish_source_failed", f"outbox={row['id']} error={exc!r}")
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
