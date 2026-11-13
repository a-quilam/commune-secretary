"""Rich Messages: разбор входящих блоков и исходящая публикация с откатом.

Итоговый протокол (is_final_protocol=True) публикуется настоящим Rich
Message: build_protocol_blocks превращает renderer-текст в блоки
(heading/list/divider/footer/paragraph, статусные строки — bold+plain
RichText), split_protocol_blocks делит на части по лимитам API
(<=30000 символов, <=400 блоков), многочастность — отдельными
sendRichMessage. Молчаливой подмены rich->text нет: в режиме use_rich="on"
ошибка sendRichMessage кидает RichPublishError (запись остаётся pending
в outbox); в режиме auto откат фиксируется в PublishResult
(fell_back=True, note с причиной).
"""

from __future__ import annotations

import re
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

    async def send_rich_message(
        self, chat_id, rich_message, message_thread_id=None, **extra
    ) -> dict: ...

    async def send_document(
        self, chat_id, document, filename=..., caption=None, message_thread_id=None, **extra
    ) -> dict: ...

    async def send_message(
        self, chat_id, text, reply_markup=None, message_thread_id=None, parse_mode=None, **extra
    ) -> dict: ...


@dataclass
class PublishResult:
    """Итог публикации: каким методом отправлено и был ли откат от rich."""

    sent_method: str  # sendRichMessage | sendDocument | sendMessage
    message_id: int
    fell_back: bool
    note: str


class RichPublishError(Exception):
    """use_rich="on": sendRichMessage не удался — молчаливый откат запрещён.

    Публикация остаётся pending в outbox (deliver_one ловит Exception и
    планирует повтор); подмена rich на sendMessage/sendDocument недопустима.
    """


# Лимиты sendRichMessage (официальный Bot API): 32768 UTF-8 символов на текст
# rich message, 500 блоков с учётом вложенных. Отправляем с запасом.
RICH_LIMIT_CHARS = 30000
RICH_LIMIT_BLOCKS = 400


def _flat_texts(obj: Any) -> list[str]:
    """Все текстовые узлы структуры блоков (рекурсивно) в порядке следования.

    paragraph/heading/footer: поле text (строка или список RichText-узлов);
    list: items[].blocks; divider: текста нет.
    """
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        out: list[str] = []
        for x in obj:
            out.extend(_flat_texts(x))
        return out
    if isinstance(obj, dict):
        out = []
        t = obj.get("text")
        if t is not None:
            out.extend(_flat_texts(t))
        for key in ("blocks", "items"):
            for sub in obj.get(key) or []:
                out.extend(_flat_texts(sub))
        return out
    return []


def flat_text_of(obj: Any) -> str:
    """Плоский текст блоков КАК ЧИТАТЕЛЬ: RichText-массивы соединяются без
    разделителя (bold+plain = одна строка), блоки — с "\\n".

    Используется для payload частей (final_protocol_part): текст части
    построчно совпадает с readable-текстом rich-сообщения.
    """

    def node(o: Any) -> str:
        if isinstance(o, str):
            return o
        if isinstance(o, list):
            return "".join(node(x) for x in o)
        if isinstance(o, dict):
            segs: list[str] = []
            t = o.get("text")
            if t is not None:
                segs.append(node(t))
            for key in ("blocks", "items"):
                for sub in o.get(key) or []:
                    segs.append(node(sub))
            return "\n".join(s for s in segs if s != "") if segs else ""
        return ""

    if isinstance(obj, list):
        return "\n".join(node(b) for b in obj)
    return node(obj)


def _block_weight(b: dict) -> tuple[int, int]:
    """Вес блока: (символы текста, число блоков с учётом вложенных)."""
    chars = sum(len(t) for t in _flat_texts(b))
    count = 1
    for key in ("blocks", "items"):
        for sub in b.get(key) or []:
            sc, sn = _block_weight(sub)
            chars += sc
            count += sn
    return chars, count


def split_protocol_blocks(
    blocks: list[dict], limit_blocks: int = RICH_LIMIT_BLOCKS, limit_chars: int = RICH_LIMIT_CHARS
) -> list[list[dict]]:
    """Разделить блоки на части для sendRichMessage по смысловым границам.

    Элемент списка (item) никогда не рвётся; list-блок, не влезающий в часть
    целиком, делится МЕЖДУ частями по элементам (каждая часть получает свой
    list-блок с целыми item'ами) — иначе один длинный список нельзя было бы
    отправить вовсе. Пустых частей нет. Заголовок (heading) не остаётся
    последним блоком части: «висячий» заголовок переезжает в начало следующей
    части (иначе часть заканчивалась бы заголовком раздела без содержимого).
    """

    def weight(b: dict) -> tuple[int, int]:
        chars, count = _block_weight(b)
        if b.get("type") == "list":
            count += 1  # сам list-блок считается в лимите блоков
        return chars, count

    parts: list[list[dict]] = []
    cur: list[dict] = []
    cur_chars = 0
    cur_blocks = 0

    def flush() -> None:
        nonlocal cur, cur_chars, cur_blocks
        if cur:
            parts.append(cur)
            cur = []
            cur_chars = 0
            cur_blocks = 0

    def append_block(b: dict, chars: int, count: int) -> None:
        nonlocal cur, cur_chars, cur_blocks
        if cur and (cur_chars + chars > limit_chars or cur_blocks + count > limit_blocks):
            # не оставлять висячий заголовок в конце части: перенести его в
            # следующую (заголовки малы, запас лимита 30000/32768 велик)
            moved: list[dict] = []
            while cur and cur[-1].get("type") == "heading":
                h = cur.pop()
                h_chars, h_count = weight(h)
                moved.append(h)
                cur_chars -= h_chars
                cur_blocks -= h_count
            flush()
            for h in reversed(moved):
                h_chars, h_count = weight(h)
                cur.append(h)
                cur_chars += h_chars
                cur_blocks += h_count
        cur.append(b)
        cur_chars += chars
        cur_blocks += count

    for b in blocks:
        if b.get("type") == "list":
            # делим список на группы ЦЕЛЫХ item'ов
            groups: list[list[dict]] = []
            g: list[dict] = []
            g_chars = 0
            g_count = 0
            for it in b.get("items") or []:
                i_chars, i_count = weight(it)
                if g and (g_chars + i_chars > limit_chars or g_count + i_count + 1 > limit_blocks):
                    groups.append(g)
                    g = []
                    g_chars = 0
                    g_count = 0
                g.append(it)
                g_chars += i_chars
                g_count += i_count
            if g:
                groups.append(g)
            for group in groups:
                sub = {**b, "items": group}
                s_chars, s_count = weight(sub)
                append_block(sub, s_chars, s_count)
            continue

        chars, count = weight(b)
        append_block(b, chars, count)
    flush()
    return parts


async def _send_rich_parts(
    api: _ApiLike, chat_id: int, parts: list[list[dict]], thread_id: int | None
) -> list[dict]:
    """Отправить все части; вернуть message-результаты (message_id'ы)."""
    results: list[dict] = []
    for part in parts:
        rich_message: dict[str, Any] = {"blocks": part}
        results.append(
            await api.send_rich_message(chat_id, rich_message, message_thread_id=thread_id)
        )
    return results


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


# ==== построение rich-блоков итогового протокола ====

# Заголовок документа (первая строка renderer-текста).
_PROTOCOL_HEADER_RE = re.compile(r"^📋 Актуализированный протокол\b")
# Заголовки разделов: строка РОВНО равна одной из них (после strip).
_PROTOCOL_SECTION_TITLES = (
    "Задачи:",
    "Обсуждения:",
    "Коллективные решения:",
    "Примечания:",
    "📎 Дополнения к протоколу",
)
# Нумерованный пункт: «1.», «12)».
_NUM_ITEM_RE = re.compile(r"^(\d{1,3})[.)]\s")
# Статусная строка задачи: эмодзи + текст до первой точки («✅ Сделано.»),
# ответственный/остаток — plain (bold только на шапке статуса).
_TASK_STATUS_HEAD_RE = re.compile(r"^(?:✅|🛠|💤|🧱|🗳️|🗣|⚪) [^.]+(?:\.[^.]+)*\.")
_TASK_STATUS_RE = re.compile(r"^(?:✅|🛠|💤|🧱|🗳️|🗣|⚪) .*\.\s.*")
# Комментарий под задачей.
_COMMENT_RE = re.compile(r"^Комментарий:\s?")
# Подпись бота (последняя строка документа).
_FOOTER_PREFIX = "Собрано «Распределённым секретарём"
_DIVIDER = "—"


def _bold_head_line(line: str, head_re: re.Pattern[str]) -> list[dict]:
    """Статусная/комментарий-строка как RichText: bold на «шапке», остальное plain.

    Пример: «✅ Сделано. Ответственный: Ян» ->
    [{"type": "bold", "text": "✅ Сделано"}, {"type": "plain", "text": ". Ответственный: Ян"}].
    Конкатенация plain-частей даёт исходную строку дословно.
    """
    m = head_re.match(line)
    if not m:
        return [{"type": "paragraph", "text": line}]
    head, rest = m.group(0).rstrip(), line[len(m.group(0)) :]
    rich: list[dict] = [{"type": "bold", "text": head}]
    if rest:
        rich.append({"type": "plain", "text": rest})
    return [{"type": "paragraph", "text": rich}]


def _status_rich(line: str) -> list[dict]:
    """RichText-узлы статусной строки задачи («✅ Сделано. Ответственный: Ян»):
    bold — «✅ Сделано.», plain — « Ответственный: Ян»."""
    return _bold_head_line(line, _TASK_STATUS_HEAD_RE)


def _comment_rich(line: str) -> list[dict]:
    """RichText-узлы строки комментария («Комментарий: текст»):
    bold — «Комментарий:», plain — « текст»."""
    return _bold_head_line(line, re.compile(r"^Комментарий:"))


def build_protocol_blocks(text: str) -> list[dict]:
    """Итоговый документ (renderer-текст) -> rich-блоки, строки дословно.

    Инвариант: конкатенация text-полей всех блоков (рекурсивно, с "\\n"
    на элемент списка) содержит каждую непустую строку исходника ровно
    один раз. Пустые строки — разметка, в блоки не попадают.
    """
    lines = text.splitlines()
    out: list[dict] = []
    pending_list: list[dict] | None = None  # текущий открытый list-блок

    def flush_list() -> None:
        nonlocal pending_list
        if pending_list:
            out.append(pending_list)
            pending_list = None

    prev_numbered = False
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            # пустая строка НЕ закрывает список: статусные строки идут
            # в элементе списка только непосредственно за пунктом
            prev_numbered = False
            continue
        stripped = line.strip()

        if _PROTOCOL_HEADER_RE.match(stripped) and not out and pending_list is None:
            flush_list()
            out.append({"type": "heading", "text": line, "size": 2})
            prev_numbered = False
            continue

        if stripped in _PROTOCOL_SECTION_TITLES and not prev_numbered:
            # заголовок раздела; строка вида «Задачи:» СРАЗУ после пункта —
            # продолжение многострочного пункта (не заголовок)
            flush_list()
            out.append({"type": "heading", "text": line, "size": 4})
            prev_numbered = False
            continue

        if line == _DIVIDER and not prev_numbered:
            flush_list()
            out.append({"type": "divider"})
            prev_numbered = False
            continue

        if stripped.startswith(_FOOTER_PREFIX) and not prev_numbered:
            flush_list()
            out.append({"type": "footer", "text": line})
            prev_numbered = False
            continue

        m = _NUM_ITEM_RE.match(stripped)
        if m:
            # нумерованный пункт: открыть/продолжить list-группу
            if pending_list is None:
                pending_list = {"type": "list", "items": []}
            pending_list["items"].append(
                {
                    "blocks": [{"type": "paragraph", "text": line}],
                    "value": int(m.group(1)),
                }
            )
            prev_numbered = True
            continue

        if pending_list is not None and pending_list["items"]:
            # многострочный пункт: продолжение без числового маркера (а также
            # статусная строка/комментарий) — В ТОМ ЖЕ элементе списка, дословно
            if _TASK_STATUS_RE.match(stripped):
                pending_list["items"][-1]["blocks"].extend(_status_rich(line))
                continue
            if _COMMENT_RE.match(stripped):
                pending_list["items"][-1]["blocks"].extend(_comment_rich(line))
                continue
            # обычная строка: продолжение пункта (перенос), не новый блок
            pending_list["items"][-1]["blocks"].append({"type": "paragraph", "text": line})
            continue

        flush_list()
        out.append({"type": "paragraph", "text": line})
        prev_numbered = False

    flush_list()
    return out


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
    is_final_protocol: bool = False,
) -> PublishResult:
    """Отправить сообщение: rich при on/auto, при ошибке — откат (кроме on).

    use_rich == "off" — сразу обычный путь (не считается откатом).
    Итоговый протокол (is_final_protocol=True) идёт rich-блоками ЛЮБОЙ
    длины: build_protocol_blocks -> split_protocol_blocks -> sendRichMessage
    на каждую часть; документ (bytes) при наличии отправляется вторым
    сообщением как архив (sendDocument с filename).
    НЕ-протокольные тексты (уведомления): _text_blocks, только <= TG_TEXT_LIMIT.
    use_rich == "on": ошибка sendRichMessage КИДАЕТ RichPublishError —
    молчаливой подмены rich->text нет, публикация остаётся pending в outbox.
    use_rich == "auto": откат на sendMessage/sendDocument с журналированием
    (fell_back=True, note с причиной).
    """
    if is_final_protocol and use_rich in ("on", "auto"):
        blocks = build_protocol_blocks(text)
        parts = split_protocol_blocks(blocks)
        try:
            results = await _send_rich_parts(api, chat_id, parts, thread_id)
        except TelegramError as e:
            if use_rich == "on":
                raise RichPublishError(
                    f"sendRichMessage недоступен (status={e.status}): {e.description}"
                ) from e
            note = f"sendRichMessage недоступен (status={e.status}): {e.description}"
            return await _fallback(api, chat_id, thread_id, text, document, note, filename=filename)
        except RichPublishError:
            raise
        except Exception as e:  # защита от неожиданных форматов ответа
            if use_rich == "on":
                raise RichPublishError(f"sendRichMessage упал: {e!r}") from e
            note = f"sendRichMessage упал: {e!r}"
            return await _fallback(api, chat_id, thread_id, text, document, note, filename=filename)
        note = f"parts={len(parts)}" if len(parts) > 1 else ""
        if document is not None:
            await api.send_document(
                chat_id,
                document,
                filename=filename or _protocol_filename(),
                caption=_short_caption(text),
                message_thread_id=thread_id,
            )
        return PublishResult(
            sent_method="sendRichMessage",
            message_id=int((results[0] or {}).get("message_id", 0)),
            fell_back=False,
            note=note,
        )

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
                if use_rich == "on":
                    raise RichPublishError(
                        f"sendRichMessage недоступен (status={e.status}): {e.description}"
                    ) from e
                note = f"sendRichMessage недоступен (status={e.status}): {e.description}"
            except Exception as e:  # защита от неожиданных форматов ответа
                if use_rich == "on":
                    raise RichPublishError(f"sendRichMessage упал: {e!r}") from e
                note = f"sendRichMessage упал: {e!r}"
            return await _fallback(api, chat_id, thread_id, text, document, note, filename=filename)
    plain_note = "документ отправлен файлом" if document is not None else "use_rich=off"
    return await _fallback(
        api, chat_id, thread_id, text, document, plain_note, fell_back=False, filename=filename
    )


async def _send_rich(api, chat_id: int, blocks: list[dict], thread_id: int | None) -> dict:
    """sendRichMessage через send_rich_message либо через call (совместимость с FakeApi)."""
    send = getattr(api, "send_rich_message", None)
    if send is not None:
        return await send(chat_id, {"blocks": blocks}, message_thread_id=thread_id)
    payload: dict[str, Any] = {"chat_id": chat_id, "rich_message": {"blocks": blocks}}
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
