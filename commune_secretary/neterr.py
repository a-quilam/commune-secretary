"""Диагностика сетевых сбоев: единая таксономия для Telegram и LLM-транспорта.

Пустое «network error:» (живой дефект 12.11.2026) недостаточно информативно:
не различить connect-таймаут, read-таймаут, отказ локального прокси 127.0.0.1:3130
и обрыв соединения. Здесь — один хелпер, который по httpx-исключению называет
тип исключения, класс причины и операцию. Токены в текст не попадают (исключения
httpx содержат только хост/порт, URL с токеном не форматировался никогда).
"""

from __future__ import annotations

import httpx

# человекочитаемые причины по типу исключения (порядок важен: от частного к общему)
_CAUSES: tuple[tuple[type[Exception], str], ...] = (
    (httpx.ConnectTimeout, "connect timeout (сервер/прокси не ответил на установку соединения)"),
    (httpx.ReadTimeout, "read timeout (соединение установлено, ответ не пришёл вовремя)"),
    (httpx.WriteTimeout, "write timeout (тело запроса не отправлено вовремя)"),
    (httpx.PoolTimeout, "pool timeout (лимит соединений)"),
    (httpx.ProxyError, "proxy error (локальный HTTP-прокси недоступен/ошибся)"),
    (httpx.ConnectError, "connect error (отказ в соединении / DNS / прокси не слушает)"),
    (httpx.RemoteProtocolError, "disconnect (сервер оборвал соединение без ответа)"),
    (httpx.ReadError, "read error (обрыв при чтении ответа)"),
)


def classify_net_error(e: Exception) -> str:
    """Класс причины: timeout / proxy error / disconnect / connect error / иное."""
    for cls, cause in _CAUSES:
        if isinstance(e, cls):
            return cause
    detail = str(e).strip().splitlines()[0] if str(e).strip() else ""
    return detail or "транспортная ошибка"


def net_err(op: str, e: Exception) -> str:
    """Строка для лога/исключения: «операция: network error [Тип]: причина | детали»."""
    kind = type(e).__name__
    detail = str(e).strip().splitlines()[0] if str(e).strip() else ""
    cause = classify_net_error(e)
    return f"{op}: network error [{kind}]: {cause}" + (f" | {detail}" if detail else "")
