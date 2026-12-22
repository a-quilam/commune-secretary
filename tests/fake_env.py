"""Тестовая инфраструктура: фальшивые Telegram, часы и утилиты.

Ни один тест не выходит в сеть. FakeApi воспроизводит контракт BotApi
(см. commune_secretary/tg/api.py) и записывает все вызовы для проверок.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from commune_secretary.clock import DEFAULT_TZ, FakeClock
from commune_secretary.domain import Member
from commune_secretary.storage import Repo

__all__ = [
    "FakeApi",
    "TelegramError",
    "FakeClock",
    "Harness",
    "make_message",
    "make_edited_message",
    "make_callback_update",
    "make_document_message",
    "mk_member",
    "MSK",
]


class TelegramError(Exception):
    """Ошибка Telegram API (как её отдаёт HTTP-слой)."""

    def __init__(self, status: int, description: str, retry_after: int | None = None):
        super().__init__(f"Telegram {status}: {description}")
        self.status = status
        self.description = description
        self.retry_after = retry_after


def MSK(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    from zoneinfo import ZoneInfo

    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(DEFAULT_TZ))


@dataclass
class SentCall:
    method: str
    payload: dict
    result: Any
    at: datetime


class FakeApi:
    """Фальшивый Telegram. Реализует контракт BotApi, пишет журнал вызовов.

    Имитирует важные стороны настоящего API:
    - message_id автоинкремент по чату;
    - send_message/send_document/edit_message_text валидируют лимиты (4096/1024);
    - управляемые сбои: fail(method, error) — следующий вызов метода бросит TelegramError.
    """

    LIMIT_TEXT = 4096
    LIMIT_CAPTION = 1024

    def __init__(self, bot_id: int = 777000, bot_username: str = "commune_secretary_bot"):
        self.bot_id = bot_id
        self.bot_username = bot_username
        self.calls: list[SentCall] = []
        self.updates: list[dict] = []
        self.get_updates_calls = 0
        self._next_msg_id: dict[int, int] = {}
        self._failures: dict[str, TelegramError] = {}
        self._known_message_texts: dict[tuple[int, int], str] = {}
        self._known_message_markups: dict[tuple[int, int], dict] = {}
        self.now: datetime = datetime.now(tz=UTC)

    # ---- управление ----
    def push_update(self, update: dict) -> None:
        msg = update.get("message") or update.get("edited_message")
        if msg is not None and not (msg.get("from") or {}).get("is_bot", False):
            self._note_incoming(msg)
        self.updates.append(update)

    def fail(self, method: str, error: TelegramError) -> None:
        self._failures[method] = error

    def clear_failures(self) -> None:
        self._failures.clear()

    def _maybe_fail(self, method: str) -> None:
        """Управляемый сбой действует и на прямые вызовы метода, не только через call()."""
        err = self._failures.pop(method, None)
        if err:
            raise err

    def messages(self, chat_id: int, method: str | None = None) -> list[SentCall]:
        return [
            c
            for c in self.calls
            if c.payload.get("chat_id") == chat_id and (method is None or c.method == method)
        ]

    def last(self, chat_id: int | None = None, method: str | None = None) -> SentCall | None:
        out = self.calls
        if chat_id is not None:
            out = [c for c in out if c.payload.get("chat_id") == chat_id]
        if method is not None:
            out = [c for c in out if c.method == method]
        return out[-1] if out else None

    @property
    def offset(self) -> int:
        return self._next_msg_id.get(-1, 0)

    # ---- контракт BotApi ----
    async def get_me(self) -> dict:
        return {
            "id": self.bot_id,
            "is_bot": True,
            "first_name": "Секретарь",
            "username": self.bot_username,
        }

    async def get_updates(
        self, offset: int, timeout: int, allowed_updates: list[str]
    ) -> list[dict]:
        self.get_updates_calls += 1
        if timeout:
            await asyncio.sleep(0)
        out = [u for u in self.updates if u["update_id"] >= offset]
        self.updates = [u for u in self.updates if u["update_id"] < offset]
        return out

    async def call(self, method: str, payload: dict) -> dict:
        err = self._failures.pop(method, None)
        if err:
            raise err
        handler = {
            "sendMessage": self.send_message,
            "editMessageText": self.edit_message_text,
            "sendDocument": self.send_document,
            "sendRichMessage": self.send_rich_message,
            "deleteMessage": self.delete_message,
            "answerCallbackQuery": self.answer_callback_query,
            "editMessageReplyMarkup": self.edit_message_reply_markup,
            "getChatMember": self.get_chat_member,
            "getMe": self.get_me,
        }.get(method)
        if handler is None:
            # неизвестный метод: реальные API отвечают 404
            raise TelegramError(404, f"Method not found: {method}")
        return await handler(**payload)

    def _record(self, method: str, payload: dict, result: Any) -> Any:
        self.calls.append(SentCall(method, payload, result, datetime.now(tz=UTC)))
        return result

    def _alloc_id(self, chat_id: int) -> int:
        nxt = self._next_msg_id.get(chat_id, 0) + 1
        self._next_msg_id[chat_id] = nxt
        return 1000 + nxt

    def _note_incoming(self, payload: dict) -> None:
        """Запомнить сообщение пользователя (update): в реальном Telegram бот
        может удалить своё сообщение в личке ≤48 ч; FakeApi должен знать его
        message_id, иначе deleteMessage отбивается «not found»."""
        chat = payload.get("chat") or {}
        cid, mid = chat.get("id"), payload.get("message_id")
        if isinstance(cid, int) and isinstance(mid, int):
            self._known_message_texts.setdefault((cid, mid), payload.get("text") or "")
            self._known_message_markups.setdefault((cid, mid), {})

    def _check_kb(self, reply_markup: dict | None) -> None:
        if not reply_markup:
            return
        rows = reply_markup.get("inline_keyboard", [])
        for row in rows:
            for btn in row:
                data = btn.get("callback_data", "")
                if len(data.encode()) > 64:
                    raise TelegramError(400, "BUTTON_DATA_INVALID: callback_data too long")

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        **extra,
    ) -> dict:
        self._maybe_fail("sendMessage")
        self._check_kb(reply_markup)
        if len(text) > self.LIMIT_TEXT:
            raise TelegramError(400, "MESSAGE_TOO_LONG")
        mid = self._alloc_id(chat_id)
        result = {"message_id": mid, "chat": {"id": chat_id}, "date": 0, "text": text}
        self._known_message_texts[(chat_id, mid)] = text
        self._known_message_markups[(chat_id, mid)] = reply_markup or {}
        return self._record(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": reply_markup,
                "message_thread_id": message_thread_id,
                "parse_mode": parse_mode,
                **extra,
            },
            result,
        )

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
        **extra,
    ) -> dict:
        self._maybe_fail("editMessageText")
        self._check_kb(reply_markup)
        if len(text) > self.LIMIT_TEXT:
            raise TelegramError(400, "MESSAGE_TOO_LONG")
        if (chat_id, message_id) not in self._known_message_texts:
            raise TelegramError(400, "Bad Request: message to edit not found")
        self._known_message_texts[(chat_id, message_id)] = text
        self._known_message_markups[(chat_id, message_id)] = reply_markup or {}
        result = {"message_id": message_id, "chat": {"id": chat_id}, "text": text}
        return self._record(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": reply_markup,
                "parse_mode": parse_mode,
                **extra,
            },
            result,
        )

    async def send_document(
        self,
        chat_id: int,
        document: bytes,
        filename: str = "file.txt",
        caption: str | None = None,
        message_thread_id: int | None = None,
        **extra,
    ) -> dict:
        self._maybe_fail("sendDocument")
        if caption and len(caption) > self.LIMIT_CAPTION:
            raise TelegramError(400, "MESSAGE_TOO_LONG")
        mid = self._alloc_id(chat_id)
        result = {
            "message_id": mid,
            "chat": {"id": chat_id},
            "document": {"file_name": filename, "file_size": len(document)},
        }
        return self._record(
            "sendDocument",
            {
                "chat_id": chat_id,
                "document": document,
                "filename": filename,
                "caption": caption,
                "message_thread_id": message_thread_id,
                **extra,
            },
            result,
        )

    async def send_rich_message(
        self, chat_id: int, rich_message: dict, message_thread_id: int | None = None, **extra
    ) -> dict:
        """sendRichMessage: native contract (blocks/items/cells/depth/columns)."""
        self._maybe_fail("sendRichMessage")
        if not isinstance(rich_message, dict):
            raise TelegramError(400, "Bad Request: rich_message is required")
        present = [k for k in ("blocks", "html", "markdown") if rich_message.get(k) is not None]
        if len(present) != 1:
            raise TelegramError(400, "Bad Request: exactly one of blocks/html/markdown is required")
        blocks = rich_message.get("blocks")
        if present[0] != "blocks":
            joined_text = str(rich_message.get(present[0]) or "")
        else:
            if not isinstance(blocks, list):
                raise TelegramError(400, "Bad Request: blocks must be a list")
            count = 0
            max_depth = 0
            max_cols = 0
            joined: list[str] = []

            def walk_text(obj: Any) -> None:
                if isinstance(obj, str):
                    joined.append(obj)
                elif isinstance(obj, list):
                    for x in obj:
                        walk_text(x)
                elif isinstance(obj, dict):
                    t = obj.get("text")
                    if isinstance(t, str):
                        joined.append(t)
                    elif isinstance(t, (list, dict)):
                        walk_text(t)
                    if "summary" in obj:
                        walk_text(obj.get("summary"))
                    for row in obj.get("cells") or []:
                        for cell in row:
                            walk_text(cell.get("text", "") if isinstance(cell, dict) else cell)

            def walk_blocks(items: list, depth: int) -> None:
                nonlocal count, max_depth, max_cols
                for b in items:
                    if not isinstance(b, dict):
                        raise TelegramError(400, "Bad Request: invalid block")
                    count += 1
                    max_depth = max(max_depth, depth)
                    walk_text(b)
                    for key in ("blocks", "items"):
                        value = b.get(key)
                        if value is None:
                            continue
                        if not isinstance(value, list):
                            raise TelegramError(400, f"Bad Request: {key} must be a list")
                        for sub in value:
                            if not isinstance(sub, dict):
                                raise TelegramError(400, "Bad Request: invalid nested block")
                            if key == "items":
                                count += 1
                                max_depth = max(max_depth, depth + 1)
                                if not isinstance(sub.get("blocks"), list):
                                    raise TelegramError(400, "Bad Request: invalid list item")
                                if "has_checkbox" in sub and sub.get("has_checkbox") is not True:
                                    raise TelegramError(
                                        400, "Bad Request: has_checkbox may only be True"
                                    )
                                if "is_checked" in sub and sub.get("has_checkbox") is not True:
                                    raise TelegramError(
                                        400, "Bad Request: is_checked requires has_checkbox=True"
                                    )
                                walk_blocks(sub["blocks"], depth + 2)
                            else:
                                walk_blocks([sub], depth + 1)
                    cells = b.get("cells")
                    if cells is not None:
                        if not isinstance(cells, list) or not cells:
                            raise TelegramError(400, "Bad Request: invalid table")
                        for row in cells:
                            count += 1
                            if not isinstance(row, list):
                                raise TelegramError(400, "Bad Request: invalid table row")
                            max_cols = max(max_cols, len(row))

            walk_blocks(blocks, 1)
            if count > 500:
                raise TelegramError(400, "Bad Request: RICH_MESSAGE_TOO_MANY_BLOCKS")
            if max_depth > 16:
                raise TelegramError(400, "Bad Request: RICH_MESSAGE_TOO_DEEP")
            if max_cols > 20:
                raise TelegramError(400, "Bad Request: RICH_TABLE_TOO_MANY_COLUMNS")
            joined_text = "\n".join(joined)
        if len(joined_text) > 32768:
            raise TelegramError(400, "Bad Request: RICH_MESSAGE_TOO_LONG")
        mid = self._alloc_id(chat_id)
        return self._record(
            "sendRichMessage",
            {
                "chat_id": chat_id,
                "rich_message": rich_message,
                "message_thread_id": message_thread_id,
                **extra,
            },
            {"message_id": mid, "chat": {"id": chat_id}, "rich_message": rich_message},
        )

    async def delete_message(self, chat_id: int, message_id: int) -> dict:
        try:
            self._maybe_fail("deleteMessage")
        except Exception as err:
            # неудавшаяся попытка тоже в журнале: тесты считают попытки удаления
            self._record(
                "deleteMessage",
                {"chat_id": chat_id, "message_id": message_id},
                {"ok": False, "error": str(err)},
            )
            raise
        if (chat_id, message_id) not in self._known_message_texts:
            err = TelegramError(400, "Bad Request: message to delete not found")
            self._record(
                "deleteMessage",
                {"chat_id": chat_id, "message_id": message_id},
                {"ok": False, "error": str(err)},
            )
            raise err
        self._known_message_texts.pop((chat_id, message_id))
        return self._record(
            "deleteMessage", {"chat_id": chat_id, "message_id": message_id}, {"ok": True}
        )

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> dict:
        return self._record(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
            {"ok": True},
        )

    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: dict | None = None, **extra
    ) -> dict:
        """editMessageReplyMarkup: убрать/заменить клавиатуру без изменения текста.

        Заглушка только выводит reply_markup из _known_message_texts-логики
        (текст не трогается) и пишет вызов в журнал. Неизвестное сообщение —
        TelegramError 400, как в реальном API.
        """
        self._maybe_fail("editMessageReplyMarkup")
        if (chat_id, message_id) not in self._known_message_texts:
            raise TelegramError(400, "Bad Request: message to edit not found")
        return self._record(
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup},
            {"message_id": message_id, "chat": {"id": chat_id}},
        )

    async def get_chat_member(self, chat_id: int, user_id: int) -> dict:
        return self._record(
            "getChatMember",
            {"chat_id": chat_id, "user_id": user_id},
            {"status": "member", "user": {"id": user_id}},
        )

    # удобное чтение последнего экрана
    def screen_text(self, chat_id: int, message_id: int) -> str:
        return self._known_message_texts.get((chat_id, message_id), "")

    def screen_markup(self, chat_id: int, message_id: int) -> dict:
        """Актуальная reply_markup сообщения (edit перезаписывает)."""
        return self._known_message_markups.get((chat_id, message_id)) or {}


# ==== конструкторы update-объектов (как их отдаёт настоящий getUpdates) ====


def make_message(
    text: str,
    user_id: int = 5001,
    chat_id: int = -1002000,
    thread_id: int | None = 55,
    message_id: int = 101,
    update_id: int | None = None,
    first_name: str = "Ян",
    username: str | None = "yan",
    date: int | None = None,
    is_bot: bool = False,
) -> dict:
    uid = update_id if update_id is not None else message_id * 10 + 1
    msg: dict[str, Any] = {
        "message_id": message_id,
        "date": date or int(MSK(2026, 1, 6, 23, 40).timestamp()),
        "text": text,
        "from": {"id": user_id, "is_bot": is_bot, "first_name": first_name},
        "chat": {"id": chat_id, "type": "supergroup", "title": "Коммуна"},
    }
    if username:
        msg["from"]["username"] = username
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {"update_id": uid, "message": msg}


def make_edited_message(msg: dict, new_text: str, update_id: int | None = None) -> dict:
    edit_date = int(MSK(2026, 1, 6, 23, 55).timestamp())
    edited = {**msg["message"], "text": new_text, "edit_date": edit_date}
    return {"update_id": update_id or msg["update_id"] + 100000, "edited_message": edited}


def make_callback_update(
    data: str,
    user_id: int = 5001,
    chat_id: int = 9001,
    message_id: int = 2001,
    callback_id: str | None = None,
    update_id: int = 90001,
    thread_id: int | None = None,
) -> dict:
    # В Telegram callback_query.id уникален для КАЖДОГО нажатия: по умолчанию
    # выводим его из update_id, чтобы повторные нажатия в тестах не выглядели
    # повторной доставкой одного и того же callback (дедуп в app её отсекает).
    if callback_id is None:
        callback_id = f"cb{update_id}"
    msg: dict[str, Any] = {
        "message_id": message_id,
        "date": 0,
        "chat": {"id": chat_id, "type": "private"},
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {
        "update_id": update_id,
        "callback_query": {
            "id": callback_id,
            "from": {"id": user_id, "is_bot": False, "first_name": "Ян"},
            "message": msg,
            "data": data,
        },
    }


def make_document_message(
    name: str = "протокол.txt",
    content: str = "Протокол",
    user_id: int = 5001,
    chat_id: int = -1002000,
    thread_id: int | None = 55,
    message_id: int = 105,
    update_id: int | None = None,
    caption: str | None = None,
) -> dict:
    uid = update_id if update_id is not None else message_id * 10 + 1
    msg: dict[str, Any] = {
        "message_id": message_id,
        "date": int(MSK(2026, 1, 6, 23, 45).timestamp()),
        "document": {"file_name": name, "mime_type": "text/plain", "file_size": len(content)},
        "from": {"id": user_id, "is_bot": False, "first_name": "Ян"},
        "chat": {"id": chat_id, "type": "supergroup", "title": "Коммуна"},
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    if caption:
        msg["caption"] = caption
    return {"update_id": uid, "message": msg}


def make_rich_message(
    blocks: list[str],
    user_id: int = 5001,
    chat_id: int = -1002000,
    thread_id: int | None = 55,
    message_id: int = 110,
    update_id: int | None = None,
) -> dict:
    """Rich Message: поле rich_message с упорядоченными текстовыми блоками.

    Реальная структура полей сверяется с официальным API при подключении;
    здесь используется обобщённое представление (defensive parsing).
    """
    uid = update_id if update_id is not None else message_id * 10 + 1
    msg: dict[str, Any] = {
        "message_id": message_id,
        "date": int(MSK(2026, 1, 6, 23, 47).timestamp()),
        "from": {"id": user_id, "is_bot": False, "first_name": "Ян"},
        "chat": {"id": chat_id, "type": "supergroup", "title": "Коммуна"},
        "rich_message": {
            "type": "compose",
            "blocks": [{"type": "paragraph", "text": b} for b in blocks],
        },
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {"update_id": uid, "message": msg}


def mk_member(
    user_id: int, name: str, username: str | None = None, variants: list[str] | None = None
) -> Member:
    return Member(
        tg_user_id=user_id,
        display_name=name,
        username=username,
        name_variants=variants or [],
        is_group_member=True,
        can_dm=True,
        registered_at=datetime.now(tz=UTC),
        updated_at=datetime.now(tz=UTC),
    )


@dataclass
class Harness:
    """Каркас полного приложения с фальшивыми зависимостями.

    Собирается в тестах; наполнение сценариев — в tests/fake_env + test_f.
    """

    clock: FakeClock
    api: FakeApi
    repo: Repo
    app: Any = None
    llm: Any = None
    settings: Any = None
    chat_id: int = -1002000
    thread_id: int = 55
    group_user: int = 5001
    n_msg: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    async def pump_updates(self, limit: int = 100) -> int:
        """Прогнать все накопленные updates через приложение (await)."""
        n = 0
        while self.api.updates and n < limit:
            upd = sorted(self.api.updates, key=lambda u: u["update_id"])[0]
            self.api.updates.remove(upd)
            await self.app.handle_update(upd)
            n += 1
        return n

    async def tick(self) -> None:
        """Выполнить все запланированные переходы, назначенные на текущий момент."""
        await self.app.handle_scheduled(self.clock.now())

    async def group_message(
        self, text: str, user_id: int | None = None, message_id: int | None = None
    ) -> None:
        """Отправить сообщение в целевой топик от имени участника группы."""
        self.api.push_update(
            make_message(
                text,
                user_id=user_id if user_id is not None else self.group_user,
                chat_id=self.chat_id,
                thread_id=self.thread_id,
                message_id=message_id if message_id is not None else 100 + self.n_msg,
            )
        )
        self.n_msg += 1
        await self.pump_updates()
