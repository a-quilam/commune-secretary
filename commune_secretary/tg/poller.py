"""Long polling: getUpdates -> по порядку on_update -> offset сохраняется.

Ошибки API/сети при get_updates не прерывают цикл: пауза, продолжение.
Идемпотентность повторной доставки — ответственность on_update (repo.claim_update),
но Poller никогда не выдаёт update дважды: offset растёт и фильтрует старые.

Долговечность: offset сохраняется ТОЛЬКО для обновлений, которые on_update
принял (сохранил в durable-очередь до возврата). Сбой/исключение на обновлении
оставляет offset на нём — событие придёт снова (at-least-once), потери нет.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from .api import LONG_POLL_TIMEOUT, TelegramError

log = logging.getLogger(__name__)

PAUSE_ON_ERROR = 3.0  # секунд паузы после сбоя get_updates


class Poller:
    """Цикл long polling над BotApi-совместимым api (FakeApi тоже подходит)."""

    def __init__(
        self,
        api,
        on_update: Callable[[dict], Awaitable[None]],
        offset_store: Callable[[], int],
        offset_save: Callable[[int], None],
        allowed_updates: list[str] | None = None,
        stop: asyncio.Event | None = None,
    ):
        self._api = api
        self._on_update = on_update
        self._offset_store = offset_store
        self._offset_save = offset_save
        self._allowed_updates = allowed_updates
        self._stop = stop
        self.pause = PAUSE_ON_ERROR  # можно уменьшить в тестах
        self.last_error: str | None = None

    def _stop_requested(self) -> bool:
        return self._stop is not None and self._stop.is_set()

    async def poll_once(self) -> int:
        """Один шаг: получить updates, обработать по порядку, сдвинуть offset.

        Возвращает число обработанных. Повторно присланные (update_id < offset)
        отбрасываются — даже если сервер ошибочно отдаёт их снова.

        Гарантия доставки: offset продвигается ТОЛЬКО по непрерывному префиксу
        успешно принятых обновлений. on_update обязан сначала сохранить событие
        (durable, SQLite), и лишь затем вернуть управление. Если on_update
        бросил исключение или вернул явный False, offset остаётся на этом
        обновлении: Telegram доставит его снова, потери события нет.
        """
        offset = self._offset_store()
        updates = await self._api.get_updates(offset, LONG_POLL_TIMEOUT, self._allowed_updates)
        fresh = [u for u in updates if isinstance(u, dict) and u.get("update_id", 0) >= offset]
        processed = 0
        new_offset = offset
        for upd in fresh:
            try:
                accepted = await self._on_update(upd)
            except Exception:
                log.exception(
                    "on_update %s не удался: offset не продвигается (повтор сервера)",
                    upd.get("update_id"),
                )
                break
            if accepted is False:
                # событие не принято (например отвергнуто): дальше не двигаемся,
                # иначе последующие updates «перепрыгнули» бы непринятое
                break
            candidate = int(upd["update_id"]) + 1
            if candidate > new_offset:
                new_offset = candidate
            processed += 1
        if new_offset > offset:
            self._offset_save(new_offset)
        return processed

    async def run_forever(self) -> None:
        """Цикл до установки stop. Сбои get_updates -> лог, пауза, продолжение."""
        while not self._stop_requested():
            try:
                await self.poll_once()
            except (TelegramError, httpx.HTTPError) as e:
                status = getattr(e, "status", 0)
                self.last_error = f"getUpdates failed (status={status}): {e}"
                log.warning("poller: %s", self.last_error)
                try:
                    await asyncio.sleep(self.pause)
                except asyncio.CancelledError:
                    raise
            else:
                # отдаём управление событийному циклу между опросами
                await asyncio.sleep(0)
