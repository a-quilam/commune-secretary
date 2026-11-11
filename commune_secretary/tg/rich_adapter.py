"""Rich Messages: разбор входящих блоков и исходящая публикация с откатом.

Молчаливой подмены rich->text нет: любой откат фиксируется в PublishResult
(fell_back=True, note с причиной).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from ..clock import DEFAULT_TZ
from ..domain import TextBlock
from ..renderer import TG_TEXT_LIMIT
from .api import TelegramError
from .normalize import _blocks_of


class _ApiLike(Protocol):
    """Минимальный интерфейс api, нужный publish (FakeApi совместим)."""

    async def send_rich_message(self, chat_id, blocks, message_thread_id=None, **extra) -> dict: ...

    async def send_document(self, chat_id, document, filename=..., caption=None,
                            message_thread_id=None, **extra) -> dict: ...

    async def send_message(self, chat_id, text, reply_markup=None, message_thread_id=None,
                           parse_mode=None, **extra) -> dict: ...


@dataclass
class PublishResult:
    """Итог публикации: каким методом отправлено и был ли откат от rich."""

    sent_method: str  # sendRichMessage | sendDocument | sendMessage
    message_id: int
    fell_back: bool
    note: str


def parse_rich_blocks(msg: dict) -> list[TextBlock]:
    """Блоки rich_message без потери порядка; обычное сообщение -> []."""
    if not isinstance(msg.get("rich_message"), dict):
        return []
    return _blocks_of(msg)


def _text_blocks(text: str) -> list[dict]:
    """ВЕСЬ текст в блоках paragraph, порядок сохранён.

    Пустые строки не становятся блоками (это только разметка), но ни одна
    непустая строка не теряется: rich-успех обязан доставить полный текст.
    """
    return [{"type": "paragraph", "text": ln} for ln in text.splitlines() if ln.strip()]


def _short_caption(text: str) -> str:
    """Короткая подпись к файлу (лимит подписи 1024, берём с запасом)."""
    head = text.strip()
    return head[:500] if head else "Протокол сессии"


def _protocol_filename() -> str:
    # время берём через storage-соглашение проекта: utcnow_iso, а не datetime.now напрямую;
    # имя файла — по московской дате публикации (публикация вт 21:30 MSK — это уже
    # следующий день по UTC, поэтому дату приводим к Europe/Moscow)
    from ..storage import utcnow_iso

    dt = datetime.fromisoformat(utcnow_iso()).astimezone(ZoneInfo(DEFAULT_TZ))
    return f"protocol_{dt:%Y-%m-%d}.txt"


async def publish(
    api: _ApiLike,
    chat_id: int,
    thread_id: int | None,
    text: str,
    document: bytes | None,
    use_rich: str,
    filename: str | None = None,
) -> PublishResult:
    """Отправить сообщение: rich при on/auto (ВЕСЬ текст блоками), при ошибке — откат.

    use_rich == "off" — сразу обычный путь (не считается откатом).
    Документ при наличии отправляется файлом protocol_<дата>.txt с подписью;
    filename из снимка (дата дедлайна) приоритетнее автогенерации.
    Rich-путь применяется только к коротким текстам без документа
    (<= TG_TEXT_LIMIT): файл и длинный текст всегда идут документом,
    никакой rich их не подменяет и не обрезает. Текст длиннее лимита без
    документа кодируется в документ на месте (защита от потери текста).
    """
    if document is None and len(text) > TG_TEXT_LIMIT:
        document = text.encode("utf-8")
    if use_rich in ("on", "auto") and document is None and len(text) <= TG_TEXT_LIMIT:
        blocks = _text_blocks(text)
        if blocks:
            try:
                result = await _send_rich(api, chat_id, blocks, thread_id)
                return PublishResult(
                    sent_method="sendRichMessage",
                    message_id=int((result or {}).get("message_id", 0)),
                    fell_back=False,
                    note="",
                )
            except TelegramError as e:
                note = f"sendRichMessage недоступен (status={e.status}): {e.description}"
            except Exception as e:  # защита от неожиданных форматов ответа
                note = f"sendRichMessage упал: {e!r}"
            return await _fallback(api, chat_id, thread_id, text, document, note, filename=filename)
    plain_note = "документ отправлен файлом" if document is not None else "use_rich=off"
    return await _fallback(api, chat_id, thread_id, text, document, plain_note, fell_back=False, filename=filename)


async def _send_rich(api, chat_id: int, blocks: list[dict], thread_id: int | None) -> dict:
    """sendRichMessage через send_rich_message либо через call (совместимость с FakeApi)."""
    send = getattr(api, "send_rich_message", None)
    if send is not None:
        return await send(chat_id, blocks, message_thread_id=thread_id)
    payload: dict[str, Any] = {"chat_id": chat_id, "blocks": blocks}
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    return await api.call("sendRichMessage", payload)


async def _fallback(
    api: _ApiLike,
    chat_id: int,
    thread_id: int | None,
    text: str,
    document: bytes | None,
    note: str,
    fell_back: bool = True,
    filename: str | None = None,
) -> PublishResult:
    """Обычный путь: файл при наличии документа, иначе текст."""
    if document is not None:
        result = await api.send_document(
            chat_id,
            document,
            filename=filename or _protocol_filename(),
            caption=_short_caption(text),
            message_thread_id=thread_id,
        )
        method = "sendDocument"
    else:
        result = await api.send_message(chat_id, text, message_thread_id=thread_id)
        method = "sendMessage"
    return PublishResult(
        sent_method=method,
        message_id=int((result or {}).get("message_id", 0)),
        fell_back=fell_back,
        note=note,
    )
