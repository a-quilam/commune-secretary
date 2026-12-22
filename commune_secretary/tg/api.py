"""BotApi — единственный модуль с сетевым доступом к Telegram (кроме llm/).

Реализует контракт BotApi: принимает/возвращает dict'ы как настоящий Bot API,
ошибки — TelegramError(status, description). Тестируется через httpx.MockTransport.
"""

from __future__ import annotations

from typing import Any

import httpx

LONG_POLL_TIMEOUT = 50  # секунд long polling в get_updates


class TelegramError(Exception):
    """Ошибка Telegram API или транспортного слоя (status=0 — сеть)."""

    def __init__(self, status: int, description: str, retry_after: int | None = None):
        super().__init__(f"Telegram {status}: {description}")
        self.status = status
        self.description = description
        self.retry_after = retry_after


def is_expired_callback_error(exc: Exception) -> bool:
    """Истёкший callback_query: ответ уже не доставить (не сбой обработки)."""
    s = str(getattr(exc, "description", "") or exc).lower()
    return "query is too old" in s or "response timeout expired" in s or "query id is invalid" in s


def _net_err(op: str, e: Exception) -> str:
    """Диагностика сетевого сбоя — единая таксономия (см. neterr.net_err)."""
    from ..neterr import net_err

    return net_err(op, e)


class BotApi:
    """HTTP-клиент Bot API. Все вызовы идут через call(); JSON-режим по умолчанию."""

    def __init__(
        self,
        token: str,
        base_url: str = "https://api.telegram.org",
        http: httpx.AsyncClient | None = None,
    ):
        self._token = token
        self._base = base_url.rstrip("/")
        self._http = http
        self._owns_http = http is None
        self._timeout = httpx.Timeout(60)

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._timeout)
        return self._http

    async def aclose(self) -> None:
        """Закрыть клиент, если он создан самим BotApi (для аккуратного выхода)."""
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    # ==== ядро ====
    async def call(self, method: str, payload: dict) -> dict:
        """POST {base}/bot{token}/{method}; ок при resp["ok"] is True -> resp["result"]."""
        url = f"{self._base}/bot{self._token}/{method}"
        client = await self._client()
        try:
            resp = await client.post(url, json=payload)
        except httpx.HTTPError as e:  # сеть/таймаут
            raise TelegramError(0, _net_err(method, e)) from e
        return self._result(resp, method)

    async def _call_multipart(
        self, method: str, files: dict, fields: dict[str, Any], timeout: httpx.Timeout | None = None
    ) -> dict:
        """Multipart-запрос (sendDocument): файлы в files=, поля — form-data."""
        url = f"{self._base}/bot{self._token}/{method}"
        data = {
            k: ("true" if v else "false") if isinstance(v, bool) else v
            for k, v in fields.items()
            if v is not None
        }
        client = await self._client()
        try:
            resp = await client.post(url, files=files, data=data, timeout=timeout)
        except httpx.HTTPError as e:
            raise TelegramError(0, _net_err(method, e)) from e
        return self._result(resp, method)

    @staticmethod
    def _result(resp: httpx.Response, method: str) -> Any:
        """Разобрать ответ: ok -> result, иначе TelegramError со статусом и описанием."""
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("ok") is True:
            return body.get("result")
        if isinstance(body, dict) and body.get("ok") is False:
            status = int(body.get("error_code") or resp.status_code or 0)
            desc = body.get("description") or f"{method} failed (HTTP {resp.status_code})"
            params = body.get("parameters") if isinstance(body.get("parameters"), dict) else {}
            retry_after = params.get("retry_after")
            try:
                retry_after = int(retry_after) if retry_after is not None else None
            except (TypeError, ValueError):
                retry_after = None
            raise TelegramError(status, str(desc), retry_after=retry_after)
        raise TelegramError(resp.status_code, f"{method} failed (HTTP {resp.status_code})")

    # ==== типизированные помощники (сигнатуры совпадают с FakeApi) ====
    async def get_me(self) -> dict:
        return await self.call("getMe", {})

    async def get_updates(
        self,
        offset: int,
        timeout: int = LONG_POLL_TIMEOUT,
        allowed_updates: list[str] | None = None,
    ) -> list[dict]:
        """Long polling: HTTP read-таймаут больше таймаута long polling."""
        payload: dict[str, Any] = {"offset": offset, "timeout": timeout}
        if allowed_updates is not None:
            payload["allowed_updates"] = allowed_updates
        http_timeout = httpx.Timeout(65, read=timeout + 10)
        url = f"{self._base}/bot{self._token}/getUpdates"
        client = await self._client()
        try:
            resp = await client.post(url, json=payload, timeout=http_timeout)
        except httpx.HTTPError as e:
            raise TelegramError(0, _net_err("getUpdates", e)) from e
        return self._result(resp, "getUpdates")  # type: ignore[return-value]

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        **extra,
    ) -> dict:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text, **extra}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        return await self.call("sendMessage", payload)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
        **extra,
    ) -> dict:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            **extra,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        return await self.call("editMessageText", payload)

    async def send_document(
        self,
        chat_id: int,
        document: bytes,
        filename: str = "file.txt",
        caption: str | None = None,
        message_thread_id: int | None = None,
        **extra,
    ) -> dict:
        files = {"document": (filename, document)}
        fields: dict[str, Any] = {"chat_id": chat_id, **extra}
        if caption is not None:
            fields["caption"] = caption
        if message_thread_id is not None:
            fields["message_thread_id"] = message_thread_id
        return await self._call_multipart("sendDocument", files, fields)

    async def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        reply_markup: dict | None = None,
        **extra,
    ) -> dict:
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, **extra}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return await self.call("editMessageReplyMarkup", payload)

    async def delete_message(self, chat_id: int, message_id: int) -> dict:
        return await self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> dict:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text is not None:
            payload["text"] = text
        return await self.call("answerCallbackQuery", payload)

    async def get_chat_member(self, chat_id: int, user_id: int) -> dict:
        return await self.call("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    async def send_rich_message(
        self, chat_id: int, rich_message: dict, message_thread_id: int | None = None, **extra
    ) -> dict:
        """sendRichMessage: rich_message (InputRichMessage) — обязательный параметр.

        InputRichMessage содержит РОВНО ОДНО из полей: blocks | html | markdown
        (верхнеуровневое поле blocks в sendRichMessage — ошибка API).
        """
        payload: dict[str, Any] = {"chat_id": chat_id, "rich_message": rich_message, **extra}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        return await self.call("sendRichMessage", payload)
