"""Long polling: getUpdates -> по порядку on_update -> offset сохраняется.

Ошибки API/сети при get_updates не прерывают цикл: пауза, продолжение.
Идемпотентность повторной доставки — ответственность on_update (repo.claim_update),
но Poller никогда не выдаёт update дважды: offset растёт и фильтрует старые.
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
        """
        offset = self._offset_store()
        updates = await self._api.get_updates(offset, LONG_POLL_TIMEOUT, self._allowed_updates)
        fresh = [u for u in updates if isinstance(u, dict) and u.get("update_id", 0) >= offset]
        for upd in fresh:
            await self._on_update(upd)
            new_offset = upd["update_id"] + 1
            if new_offset > offset:
                offset = new_offset
        if fresh:
            self._offset_save(offset)
        return len(fresh)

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
