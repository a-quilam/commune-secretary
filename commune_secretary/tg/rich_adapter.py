"""Rich Messages: разбор входящих блоков и исходящая публикация с откатом.

Итоговый протокол (is_final_protocol=True) публикуется настоящим Rich
Message: build_protocol_blocks превращает renderer-текст в блоки
(heading/list/divider/footer/paragraph, статусные строки — bold+plain
RichText), split_protocol_blocks делит на части по лимитам API
(<=30000 символов, <=400 блоков), многочастность — отдельными
sendRichMessage с нумерацией страниц.

Ограничения формата Telegram (живой дефект 16.11.2026):
  * RichText — это либо строка (plain), либо МАССИВ RichText, либо объект
    RichText* («bold»/«italic»/…). Узла {"type":"plain"} НЕ существует —
    Telegram отвечает 400 «Unsupported rich text type» и теряет всю часть.
    Остаток строки поэтому кладётся как обычная СТРОКА, а не {"type":"plain"}.
  * InputRichBlockListItem требует поле label (обязательное) — иначе
    «Can't parse InputRichBlockListItem»; value при этом опционален.

Молчаливой подмены rich->text нет: в режиме use_rich="on" ошибка
sendRichMessage кидает RichPublishError, но publish при этом ОБЯЗАН
деградировать без потери текста на уровне отправителя: deliver_one при
RichPublishError повторяет отправку обычным путём (sendDocument/sendMessage),
чтобы документ не терялся навсегда из-за формата; в режиме auto откат
фиксируется в PublishResult (fell_back=True, note с причиной).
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


# ==== построение rich-блоков итоговой СВОДКИ ====

# Заголовок документа (первая строка renderer-текста).
_PROTOCOL_HEADER_RE = re.compile(r"^📋 Актуализированный протокол")
# Заголовки разделов: строка РОВНО равна одной из них (после strip).
_PROTOCOL_SECTION_TITLES = (
    "ЗАДАЧИ",
    "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ",
    "ОБСУЖДЕНИЯ",
    "КТО НЕ ОТВЕТИЛ",
    "ОТВЕТСТВЕННЫЕ НЕ ЗАРЕГИСТРИРОВАНЫ",
)
# Нумерованный блок вопроса: «1. Заголовок».
_NUM_ITEM_RE = re.compile(r"^(\d{1,3})[.)]\s")
# Строки-ярлыки блока вопроса и шапки: «Статус: ✅ Сделано» — ярлык выделяем жирным.
_LABEL_RE = re.compile(
    r"^(Собрание|Актуализация|Вопросов|Статусы|Ответственный|Статус|Ответ):\s?"
)
# Подпись бота (последняя строка документа).
_FOOTER_PREFIX = "Собрано «Распределённым секретарём"
_DIVIDER = "—"


def _label_rich(line: str) -> list[object]:
    """RichText-строка с bold-ярлыком: [{"type":"bold","text":"Статус:"}, " …"].

    Остаток кладётся СТРОКОЙ (plain), а не {"type":"plain"}: узла «plain» в
    Bot API НЕ существует — Telegram отвечает 400 и теряет всю часть.
    Разделитель после ярлыка («Статус: ✅») сохраняется дословно: иначе плоский
    текст части («Статус:✅ Сделано») перестал бы совпадать со сводкой.
    """
    m = _LABEL_RE.match(line)
    if not m:
        return [line]
    head = m.group(0).rstrip()
    sep = m.group(0)[len(head) :]  # пробел после двоеточия, если был
    rest = sep + line[len(m.group(0)) :]
    rich: list[object] = [{"type": "bold", "text": head}]
    if rest:
        rich.append(rest)
    return rich


def build_protocol_blocks(text: str) -> list[dict]:
    """СВОДКА (renderer-текст) -> rich-блоки; строки дословно, порядок сохранён.

    Инвариант flat_text_of: конкатенация текстовых узлов всех блоков
    (рекурсивно, с "\\n" между блоками) содержит каждую непустую строку
    сводки ровно один раз. Пустые строки — разметка, в блоки не попадают.

    Каждый блок вопроса («N. заголовок» + строки ярлыков) — ОДИН элемент
    списка (list item с обязательным label), поэтому при делении на части
    блок вопроса не рвётся посередине.
    """
    lines = text.splitlines()
    out: list[dict] = []
    pending_list: dict | None = None  # текущий открытый list-блок

    def flush_list() -> None:
        nonlocal pending_list
        if pending_list:
            out.append(pending_list)
            pending_list = None

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            # пустая строка — визуальный разделитель групп сводки
            continue
        stripped = line.strip()

        if _PROTOCOL_HEADER_RE.match(stripped) and not out and pending_list is None:
            flush_list()
            out.append({"type": "heading", "text": line, "size": 2})
            continue

        if stripped in _PROTOCOL_SECTION_TITLES:
            flush_list()
            out.append({"type": "heading", "text": line, "size": 4})
            continue

        m = _NUM_ITEM_RE.match(stripped)
        if m:
            # новый блок вопроса: открыть/продолжить список; label обязателен
            if pending_list is None:
                pending_list = {"type": "list", "items": []}
            pending_list["items"].append(
                {
                    "label": m.group(1),
                    "value": int(m.group(1)),
                    "blocks": [{"type": "paragraph", "text": line}],
                }
            )
            continue

        # строки-ярлыки блока вопроса продолжают ТОТ ЖЕ элемент списка
        if pending_list is not None and pending_list["items"] and _LABEL_RE.match(stripped):
            pending_list["items"][-1]["blocks"].append(
                {"type": "paragraph", "text": _label_rich(line)}
            )
            continue

        flush_list()
        out.append({"type": "paragraph", "text": _label_rich(line)})

    flush_list()
    return out


def with_page_marks(parts: list[list[dict]]) -> list[list[dict]]:
    """Добавить нумерацию страниц: у каждой части при n>1 — заголовок «часть i/n».

    Нумерация попадает и в rich-блок, и в payload (flat_text_of), поэтому
    текст части совпадает с payload ровно. При единственной части ничего
    не добавляется (заголовок-страница не нужен).
    """
    total = len(parts)
    if total <= 1:
        return parts
    marked: list[list[dict]] = []
    for i, part in enumerate(parts, start=1):
        head = {"type": "heading", "text": f"Сводка — часть {i} из {total}", "size": 6}
        marked.append([head, *part])
    return marked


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
    part_ready: bool = False,
) -> PublishResult:
    """Отправить сообщение: rich при on/auto, при ошибке — откат (кроме on).

    use_rich == "off" — сразу обычный путь (не считается откатом).
    Итоговый протокол (is_final_protocol=True) идёт rich-блоками ЛЮБОЙ
    длины: build_protocol_blocks -> split_protocol_blocks -> sendRichMessage
    на каждую часть; документ (bytes) при наличии отправляется вторым
    сообщением как архив (sendDocument с filename).
    part_ready=True: text — УЖЕ готовая часть (из outbox, с нумерацией страниц
    от enqueue_final). Повторное деление недопустимо: вложенная нумерация
    («часть 1 из 2» внутри «часть 2 из 5») разошлась бы с payload и разорвала
    бы блоки. Часть отправляется ОДНИМ sendRichMessage.
    НЕ-протокольные тексты (уведомления): _text_blocks, только <= TG_TEXT_LIMIT.
    use_rich == "on": ошибка sendRichMessage КИДАЕТ RichPublishError —
    молчаливой подмены rich->text нет, публикация остаётся pending в outbox.
    use_rich == "auto": откат на sendMessage/sendDocument с журналированием
    (fell_back=True, note с причиной).
    """
    if is_final_protocol and use_rich in ("on", "auto"):
        blocks = build_protocol_blocks(text)
        parts = [blocks] if part_ready else with_page_marks(split_protocol_blocks(blocks))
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


async def fallback_publish(
    api: _ApiLike,
    chat_id: int,
    thread_id: int | None,
    text: str,
    document: bytes | None,
    note: str,
    filename: str | None = None,
) -> PublishResult:
    """Публичная точка отката rich->обычный путь (sendDocument/sendMessage).

    Используется delivery-слоем (publisher.deliver_one), когда rich-путь в
    режиме use_rich="on" вернул RichPublishError: документ НЕ теряется
    навсегда из-за формата (живой дефект 16.11.2026, часть 1/3 стала failed).
    Подмена журналируется (fell_back=True, note с причиной) — не молчаливая.
    """
    return await _fallback(
        api, chat_id, thread_id, text, document, note, fell_back=True, filename=filename
    )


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
