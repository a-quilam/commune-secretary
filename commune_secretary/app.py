"""Сборка приложения: транспорт, контроллер UI, планировщик, восстановление.

Один процесс asyncio: long polling + планировщик. Никаких внешних сервисов.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime

from .clock import SystemClock
from .config import Settings
from .domain import Screen, decode_cb
from .storage import Repo
from .tg.api import BotApi, TelegramError

log = logging.getLogger("secretary.app")

# Ручные команды (ТЗ C1/D1): английская официальная форма и русский текстовый
# псевдоним (кириллица недопустима в BotCommand, поэтому /анализ и /протокол
# приходят обычным текстом без bot_command entity).
_MANUAL_ANALYZE_NAMES = frozenset({"analyze", "анализ"})
_MANUAL_PROTOCOL_NAMES = frozenset({"protocol", "протокол"})


def parse_manual_command(text: str | None, bot_username: str | None = None):
    """Разобрать ручную команду: ("analyze"|"protocol", session_id|None) | None.

    Команда распознаётся ТОЛЬКО как отдельное сообщение-команда (ТЗ C1):
    первое слово — имя команды (регистр латиницы не важен), опционально
    `@bot_username` и опциональный числовой id сессии, без иного текста.
    Русские псевдонимы приходят без entity — здесь это не учитывается.
    Упоминание бота принимается, только если совпадает с его текущим username;
    при неизвестном username упоминание НЕ подтверждается (None).
    """
    s = (text or "").strip()
    if not s.startswith("/"):
        return None
    parts = s.split()
    head = parts[0][1:]
    mention = None
    if "@" in head:
        head, _, mention = head.partition("@")
    name = head.lower()
    if name not in _MANUAL_ANALYZE_NAMES and name not in _MANUAL_PROTOCOL_NAMES:
        return None
    if mention and (not bot_username or mention.lower() != bot_username.lower()):
        return None
    rest = parts[1:]
    sid: int | None = None
    if rest:
        if len(rest) == 1 and rest[0].isdigit():
            sid = int(rest[0])
        else:
            return None  # лишний текст: это не отдельная команда
    return ("analyze" if name in _MANUAL_ANALYZE_NAMES else "protocol", sid)


def create_llm(settings: Settings):
    """Фабрика LLM. auto: ключ есть -> реальный API, иначе mock (с громким предупреждением)."""
    from .llm.base import LLMError
    from .llm.mock import MockLLM
    from .llm.openai_compat import OpenAICompatLLM

    if settings.llm_mode == "real" or (settings.llm_mode == "auto" and settings.llm_api_key):
        if not settings.llm_api_key:
            raise LLMError("SECRETARY_LLM_MODE=real, но SECRETARY_LLM_API_KEY пуст")
        log.info(
            "LLM: реальный API base=%s model=%s (режим %s)",
            settings.llm_api_base,
            settings.llm_model,
            settings.llm_mode,
        )
        return OpenAICompatLLM(
            settings.llm_api_base,
            settings.llm_api_key,
            settings.llm_model,
            timeout=settings.llm_timeout,
        )
    log.warning(
        "!!! LLM_MODE=mock: используется ДЕТЕРМИНИРОВАННЫЙ fake-LLM. "
        "Это не настоящий анализ. Для реального LLM задайте SECRETARY_LLM_API_KEY."
    )
    return MockLLM()


@dataclass
class App:
    settings: Settings
    repo: Repo
    api: BotApi
    clock: object  # Clock
    llm: object  # LLMClient
    controller: object | None = None
    flow: object | None = None
    bot_id: int | None = None
    bot_username: str | None = None
    offset: int = 0
    _extra: dict = field(default_factory=dict)
    _chains: dict[int, asyncio.Task] = field(default_factory=dict)
    _answered_cqs: set[str] = field(default_factory=set)
    _pending: set = field(default_factory=set)
    _test_analysis_tasks: dict[int, asyncio.Task] = field(default_factory=dict)

    def __post_init__(self) -> None:
        from .scheduler import SessionFlow
        from .ui.controller import UIController

        self.controller = UIController(
            self.repo,
            self.clock,
            self.llm,
            self.api,
            group_chat_id=self.settings.target_chat_id,
            admin_id=self.settings.admin_user_id,
            admin_gate=self.settings.require_admin_approval,
        )
        self.controller.settings = self.settings
        # единый набор отвеченных callback_query.id: контроллер и App не дублируют answer
        self.controller.answered_cqs = self._answered_cqs
        self.flow = SessionFlow(self.repo, self.clock, self.llm, self.api, self.settings)
        self.yougile = None
        if getattr(self.settings, "yougile_mode", "legacy") != "legacy":
            from .yougile_pilot import YougilePilot

            self.yougile = YougilePilot(self.repo, self.api, self.settings, self.clock)

    # ==== жизненный цикл ====
    async def recover(self) -> None:
        """Восстановление после перезапуска: бот-identity, сессия, исходящая очередь,
        актуальные экраны участников (§22: resume-приоритеты)."""
        try:
            me = await self.api.get_me()
            self.bot_id = me["id"]
            self.bot_username = me.get("username")
        except TelegramError as exc:
            log.error("get_me не удался: %s", exc)
        if self.yougile is not None:
            try:
                # sending от упавшего процесса -> delivery_unknown (без слепого повтора)
                self.yougile.recover(self.clock.now())
            except Exception:
                log.exception("восстановление ledger пилота не удалось")
        # незавершённые обновления очереди обрабатываются ДО расписания: иначе
        # ответы, принятые до падения, не войдут в сводку дедлайна
        if self.yougile is not None:
            try:
                await self._replay_pending_updates_sync()
            except Exception:
                log.exception("возобновление очереди updates (pilot) не удалось")
            finally:
                # G13: даже сбой диагностики/инициализации не должен обходить
                # 30-секундный интервал повтора и приводить к attempts=5/dead.
                self._last_pending_retry = time.monotonic()
        else:
            try:
                self._resume_pending_updates()
            except Exception:
                log.exception("возобновление очереди updates не удалось")
        await self._restore_ui_screens()
        await self.handle_scheduled(self.clock.now())
        log.info("recovery завершён: bot_id=%s", self.bot_id)

    async def _restore_ui_screens(self) -> None:
        """Перерисовать последнее UI-сообщение каждого пользователя его
        актуальным экраном (build_resume_screen): у кого оно есть и доставляемо.

        ui_state читается прямым SQL: отдельного list-метода в Repo нет
        (storage.py вне зоны пакета D), контракт таблицы тот же.
        """
        from .ui.controller import keyboard_of
        from .ui_owner import owner as _owner

        rows = self.repo.conn.execute(
            "SELECT user_id, message_id FROM ui_ownership WHERE message_id IS NOT NULL"
            " UNION SELECT user_id, message_id FROM ui_state WHERE message_id IS NOT NULL"
        ).fetchall()
        for row in rows:
            uid, mid = row["user_id"], row["message_id"]
            own = _owner(self.repo, uid)
            if own is not None:
                kind = str(own.get("kind") or "")
                if kind == "legacy:admin":
                    continue  # админ-экран уже показан; не подменять главным
                if kind.startswith("yougile:") and self.yougile is not None:
                    own_mid = int(own.get("message_id") or mid)
                    if kind == "yougile:whois":
                        # активный вопрос о имени восстанавливается своим экраном
                        from . import yougile_whois

                        if yougile_whois.active_for_message(
                            self.repo, self.yougile.cycle_date_str(), int(uid), own_mid
                        ):
                            continue
                    try:
                        await self.yougile.restore_current(
                            int(uid), self.clock.now(), message_id=own_mid
                        )
                    except Exception:
                        log.exception("восстановление экрана пилота %s не удалось", uid)
                    continue
            screen = self.controller.build_resume_screen(uid)
            if screen is None:
                continue
            try:
                await self.api.edit_message_text(uid, mid, screen.text, keyboard_of(screen))
            except Exception as exc:
                if "not modified" in str(exc).lower():
                    continue  # экран уже актуален
                log.info(
                    "восстановление экрана %s (mid=%s) не удалось (%s): отправляю новым сообщением",
                    uid,
                    mid,
                    exc,
                )
                # старое сообщение недоступно для edit: экран должен дойти.
                # Новый ID фиксируем в ui_state ДО удаления старого, чтобы
                # не осталось двух активных клавиатур
                try:
                    msg = await self.api.send_message(uid, screen.text, keyboard_of(screen))
                except Exception as send_exc:
                    log.warning("восстановление экрана %s не доставлено: %s", uid, send_exc)
                    continue
                self.repo.set_ui_state(
                    uid, uid, msg["message_id"], self.repo.get_ui_state(uid).get("screen") or {}
                )
                try:
                    await self.api.delete_message(uid, mid)
                except Exception:
                    # старше 48 ч: остаётся неинтерактивным (ui_state уже
                    # указывает на новое сообщение, старые callbacks отклоняются)
                    with contextlib.suppress(Exception):
                        edit_kb = getattr(self.api, "edit_message_reply_markup", None)
                        if edit_kb is not None:
                            await edit_kb(uid, mid, None)

    async def run(self, stop: asyncio.Event | None = None) -> None:
        from .tg.poller import Poller

        stop = stop or asyncio.Event()
        await self.recover()
        poller = Poller(
            self.api,
            on_update=self.handle_update_nowait,
            offset_store=lambda: int(self.repo.meta_get("update_offset") or 0),
            offset_save=lambda v: self.repo.meta_set("update_offset", str(v)),
            stop=stop,
        )
        sched_task = asyncio.create_task(self._scheduler_loop(stop))
        try:
            await poller.run_forever()
        finally:
            sched_task.cancel()
            # корректная остановка (Ctrl+C): не ждать «вечный» анализ бесконечно
            try:
                await self.drain(timeout=15.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("drain при остановке не удался")
            await self._shutdown_analysis_tasks(timeout=15.0)

    async def _scheduler_loop(self, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                try:
                    await self.handle_scheduled(self.clock.now())
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("итерация планировщика не удалась")
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=60)
        except asyncio.CancelledError:
            pass

    # ==== планировщик ====
    async def handle_scheduled(self, now) -> None:
        if self.settings.test_only:
            # ручная проверка: недельный планировщик полностью выключен,
            # работает только тестовый режим (/test_start, /test_finish).
            # НО недоставленные уведомления (итог тест-анализа) повторяются:
            # запись ждёт в outbox до подтверждённой доставки, повторный
            # LLM-вызов при этом не делается (текст уже зафиксирован).
            try:
                await self.flow.flush_outbox()
            except Exception:
                log.exception("доставка outbox (test_only) не удалась (повторится)")
            return
        if self.yougile is not None and self.yougile.owns_scheduler(now):
            # Режим пилота/тени/hold: legacy-планировщик этого цикла не
            # формирует и не отправляет дублирующие задания.
            try:
                self.yougile.sync_cycle(now)
                await self._retry_pending_updates_once()
            except Exception:
                log.exception("повтор pending updates перед тиком пилота не удался")
            try:
                await self.yougile.tick(now)
            except Exception:
                log.exception("сбой пилота YouGile")
        else:
            try:
                await self.flow.tick(now)
            except Exception:
                log.exception("сбой запланированных переходов")
        try:
            self._purge_old_sessions()
        except Exception:
            log.exception("очистка старых сессий не удалась")

    def _purge_old_sessions(self) -> None:
        if self.settings.test_only:
            return  # ручная проверка: ничего не чистим
        # ограничение роста журналов: очередь updates и обработанные callbacks
        # не могут расти бесконечно (события Telegram за десятки недель)
        try:
            self.repo.purge_done_updates()
            self.repo.purge_processed_callbacks()
            self.repo.purge_processed_updates()
        except Exception:
            log.exception("очистка журналов очереди не удалась")
        s = self.repo.active_regular_session()
        if s is None:
            return
        # чистим только когда начался новый цикл (старая сессия закрыта)
        self.flow.purge_finished_sessions(s.id)

    # ==== updates: надёжная очередь (at-least-once, идемпотентные эффекты) ====
    MAX_UPDATE_ATTEMPTS = 5  # защита от бесконечного повтора некорректного события
    MAX_UPDATE_PAYLOAD = 262144  # 256 KiB: разумный предел размера update (DoS)

    async def handle_update(self, update: dict) -> None:
        """Обработать ОДНО обновление из устойчивой очереди.

        Строка очереди уже сохранена (enqueue_update) ДО продвижения offset.
        Здесь: применить эффекты (идемпотентно через repo.claim_update/версии),
        отметить 'done' при успехе, 'pending'/'dead' при сбое. Сбой одного
        обновления не останавливает остальные.
        """
        update_id = update.get("update_id")
        if update_id is None:
            await self._dispatch(update)
            return
        row = self.repo.get_update_row(int(update_id))
        if row is not None and row["status"] == "done":
            return  # уже полностью обработано: повторная доставка не меняет состояние
        event_at = None
        if row is not None and row.get("received_at"):
            with contextlib.suppress(ValueError):
                event_at = datetime.fromisoformat(str(row["received_at"]))
        dispatched = bool(row and row["ack_pending"])
        try:
            if not dispatched:
                # До ответа sendMessage ещё неизвестен id сообщения опроса.
                if (event_at and self.yougile is not None
                        and self.yougile.awaiting_poll_delivery(update, event_at)):
                    return
                await self._dispatch(update, event_at=event_at)
                dispatched = True
            self.repo.finish_update(update_id)
        except asyncio.CancelledError:
            # отмена обработчика не должна оставлять вечный claim: снимаем и
            # фиксируем попытку, чтобы очередь могла восстановить событие
            if not dispatched:
                with contextlib.suppress(Exception):
                    self.repo.unclaim_update(update_id)
            with contextlib.suppress(Exception):
                self.repo.fail_update(
                    update_id, "обработка отменена", self.MAX_UPDATE_ATTEMPTS, ack_pending=dispatched
                )
            raise
        except Exception:
            log.exception("сбой обработки update %s", update_id)
            # Если ACK уже зафиксирован, не возвращаем done в очередь.
            if row is not None and (self.repo.get_update_row(update_id) or {}).get("status") == "done":
                return
            # После успешного dispatch повторяем только ACK, даже после рестарта.
            # Экран пользователя к тому моменту уже может измениться.
            if not dispatched:
                with contextlib.suppress(Exception):
                    self.repo.unclaim_update(update_id)
            status = self.repo.fail_update(
                update_id, "обработка не удалась", self.MAX_UPDATE_ATTEMPTS, ack_pending=dispatched
            )
            if status == "dead":
                log.error("update %s помечен dead (исчерпаны попытки)", update_id)
            return

    @staticmethod
    def _update_user_key(update: dict) -> int:
        """Ключ последовательности: id пользователя (callback/message), иначе id чата, иначе 0."""
        cq = update.get("callback_query") or {}
        frm = cq.get("from") or {}
        if frm.get("id") is not None:
            return int(frm["id"])
        for kind in ("message", "edited_message"):
            msg = update.get(kind) or {}
            frm = msg.get("from") or {}
            if frm.get("id") is not None:
                return int(frm["id"])
        for kind in ("message", "edited_message", "callback_query"):
            payload = update.get(kind) or {}
            chat = (payload.get("message") or payload).get("chat") or {}
            if chat.get("id") is not None:
                return int(chat["id"])
        return 0

    def _enqueue(self, update: dict) -> tuple[bool, bool]:
        """Сохранить update в SQLite ДО продвижения Telegram offset.

        Возвращает (durable, is_new):
        - durable=True — событие гарантированно учтено (новое/уже сохранённое
          ранее в очереди, либо отвергнутое как слишком большое с записью
          'dead'): offset можно продвигать;
        - is_new=False при durable=True — повтор сервера (строка уже была) либо
          отвергнутое по размеру событие: обрабатывать заново не нужно;
        - durable=False — событие отвергнуто без следа (нет update_id): offset
          НЕ продвигается, событие будет доставлено снова.
        """
        update_id = update.get("update_id")
        if update_id is None:
            return False, False
        try:
            payload = json.dumps(update, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            payload = ""
        if len(payload.encode("utf-8", "ignore")) > self.MAX_UPDATE_PAYLOAD:
            # Слишком большое событие: безопасно фиксируем ОТКАЗ как 'dead'
            # (без сохранения полного payload — только id и причина) и
            # сообщаем Poller'у, что событие «принято». Offset продвигается,
            # иначе сервер бесконечно пересылал бы этот update, блокируя все
            # последующие. 'dead' не выбирается в list_pending_updates —
            # повторов обработки тоже нет.
            self.repo.record_dead_update(
                int(update_id), f"превышен предел размера update ({self.MAX_UPDATE_PAYLOAD} байт)"
            )
            log.error("update %s отвергнут: превышен предел размера", update_id)
            self.repo.log("update_oversized", f"update_id={update_id}")
            return True, False
        is_new = self.repo.enqueue_update(int(update_id), payload, received_at=self.clock.now())
        return True, is_new

    async def handle_update_nowait(self, update: dict) -> bool:
        """Сохранить update и запустить его обработку задачей, не блокируя polling.

        Порядок гарантий: сначала запись в БД (durable), затем — задача.
        Задачи ОДНОГО пользователя строго последовательны (его экраны/вопросы
        консистентны), разных — параллельны. Обработка идёт из очереди, поэтому
        падение процесса между приёмом и обработкой не теряет update (догон —
        см. _resume_pending_updates).

        Возвращает True, если событие принято (durable) — Poller может двигать
        offset; False — событие отвергнуто и должно прийти повторно.
        """
        durable, is_new = self._enqueue(update)
        if not durable:
            return False  # отвергнуто: offset не продвигаем
        if is_new:
            self._schedule_update(update)
        return True

    def _schedule_update(self, update: dict) -> asyncio.Task:
        """Поставить задачу обработки с сохранением порядка одного пользователя."""
        key = self._update_user_key(update)
        prev = self._chains.get(key)

        async def _runner() -> None:
            try:
                if prev is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await prev  # ошибки prev уже залогированы
                await self.handle_update(update)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("сбой задачи update %s", update.get("update_id"))

        task = asyncio.create_task(_runner())
        self._chains[key] = task
        self._pending.add(task)

        def _cleanup(t: asyncio.Task) -> None:
            self._pending.discard(t)
            if self._chains.get(key) is t:
                del self._chains[key]

        task.add_done_callback(_cleanup)
        return task

    def _resume_pending_updates(self) -> int:
        """После рестарта заново обработать незавершённые обновления очереди.

        Идемпотентность эффектов обеспечивается claim_update/версиями. Строка
        в статусе 'pending' означает, что эффекты НЕ подтверждены: возможный
        claim мог остаться от процесса, убитого между claim_update и эффектом
        (kill -9). Такой устаревший claim снимается ПЕРЕД повтором — иначе
        повторный запуск молча пропустил бы обновление, потеряв событие.
        Обновление, чьи эффекты действительно применились, имеет статус
        'done' и повторно не выбирается.
        """
        n = 0
        after_id: int | None = None
        while True:
            rows = self.repo.list_pending_updates(limit=500, after_id=after_id)
            if not rows:
                break
            for row in rows:
                after_id = int(row["update_id"])
                try:
                    update = json.loads(row["payload"])
                except (TypeError, ValueError):
                    self.repo.fail_update(
                        int(row["update_id"]), "некорректный payload", self.MAX_UPDATE_ATTEMPTS
                    )
                    continue
                if not row["ack_pending"]:
                    with contextlib.suppress(Exception):
                        self.repo.unclaim_update(int(row["update_id"]))  # устаревший claim -> повтор
                self._schedule_update(update)
                n += 1
            if len(rows) < 500:
                break
        if n:
            log.info("возобновлена обработка %d незавершённых updates", n)
            self.repo.log("updates_resumed", f"count={n}")
        return n

    def _is_pilot_update(self, update: dict, received_at: str | None = None) -> bool:
        if self.yougile is None:
            return False
        return self.yougile.is_timely_poll_update(
            update, self.clock.now().isoformat() if received_at is None else received_at
        )

    async def _retry_pending_updates_once(self) -> int:
        """Один проход повтора pending пилотных updates (не чаще раза в 30 с).

        Посторонние (не пилотные) события не задерживают тик; события
        пользователя, чья цепочка ещё активна, откладываются до её конца;
        активные claim-строки пропускаются.
        """
        now_m = time.monotonic()
        if now_m - getattr(self, "_last_pending_retry", 0.0) < 30.0:
            return 0
        self._last_pending_retry = now_m
        n = 0
        after_id: int | None = None
        while True:
            rows = self.repo.list_pending_updates(limit=500, after_id=after_id)
            if not rows:
                break
            for row in rows:
                if n >= 50:
                    return n
                uid = int(row["update_id"])
                after_id = uid
                if not row["ack_pending"] and self.repo.conn.execute(
                    "SELECT 1 FROM processed_updates WHERE update_id=?", (uid,)
                ).fetchone():
                    continue  # уже обрабатывается активной задачей
                try:
                    update = json.loads(row["payload"])
                except (TypeError, ValueError):
                    self.repo.fail_update(uid, "некорректный payload", self.MAX_UPDATE_ATTEMPTS)
                    continue
                if not row["ack_pending"] and not self._is_pilot_update(update, row["received_at"]):
                    # H04/H10: старые версии/посторонний/после дедлайна pending
                    # не порождают доставку и не блокируют заморозку сводки.
                    continue
                if self._update_user_key(update) in self._chains:
                    continue  # цепочка пользователя ещё выполняется
                # G11: retry идёт через ту же цепочку пользователя, поэтому
                # новая навигация не обгонит повторяемое событие.
                await self._schedule_update(update)
                n += 1
            if len(rows) < 500:
                break
        return n

    async def _replay_pending_updates_sync(self) -> int:
        """Пилотный рестарт: обработать pending updates ДО расписания/сводки."""
        n = 0
        after_id: int | None = None
        while True:
            rows = self.repo.list_pending_updates(limit=500, after_id=after_id)
            if not rows:
                break
            for row in rows:
                after_id = int(row["update_id"])
                try:
                    update = json.loads(row["payload"])
                except (TypeError, ValueError):
                    self.repo.fail_update(
                        int(row["update_id"]), "некорректный payload", self.MAX_UPDATE_ATTEMPTS
                    )
                    continue
                if not row["ack_pending"]:
                    with contextlib.suppress(Exception):
                        self.repo.unclaim_update(int(row["update_id"]))
                await self.handle_update(update)
                n += 1
            if len(rows) < 500:
                break
        if n:
            log.info("пилот: синхронно возобновлено %d updates", n)
            self.repo.log("updates_resumed", f"count={n} mode=sync")
        return n

    async def drain(self, timeout: float | None = None) -> None:
        """Дождаться завершения задач обработки updates И фоновых анализов.

        Задачи анализа создаются ВНУТРИ задач цепочек: drain циклически
        пересобирает множество, пока появляются новые. timeout ограничивает
        всё ожидание (корректная остановка: Ctrl+C не должен висеть на
        «вечном» анализе); по истечении незавершённые задачи отменяются.
        None — ждать без ограничения (используется тестами).
        """
        if timeout is None:
            while True:
                tasks = list(self._pending) + list(self._test_analysis_tasks.values())
                if not tasks:
                    return
                await asyncio.gather(*tasks, return_exceptions=True)
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            tasks = list(self._pending) + list(self._test_analysis_tasks.values())
            if not tasks:
                return
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                log.warning("drain: %d задач отменены по таймауту", len(tasks))
                return
            done, _ = await asyncio.wait(tasks, timeout=remaining)

    async def _shutdown_analysis_tasks(self, timeout: float = 10.0) -> None:
        """Останов анализов: не запускать новые, текущие — отменить/дождаться."""
        for t in list(self._test_analysis_tasks.values()):
            t.cancel()
        if self._test_analysis_tasks:
            await asyncio.gather(*self._test_analysis_tasks.values(), return_exceptions=True)
        # флаг analysis_running:<sid> снят в finally самого анализа;
        # отмена до finally — флаг чистим здесь (иначе рестарт не возобновит)
        for sid in list(self._test_analysis_tasks):
            key = f"analysis_running:{sid}"
            if (self.repo.meta_get(key) or "") == "1":
                with self.repo.tx() as c:
                    c.execute("DELETE FROM meta WHERE key=?", (key,))

    async def aclose(self, timeout: float = 15.0) -> None:
        """Полная корректная остановка: анализы, затем updates, SQLite закрыт."""
        await self._shutdown_analysis_tasks(timeout=timeout)
        await self.drain(timeout=timeout)
        with contextlib.suppress(Exception):
            self.repo.conn.close()

    async def _dispatch(self, update: dict, event_at: datetime | None = None) -> None:
        from .tg.normalize import parse_update

        update_id = update.get("update_id")
        if update_id is None or not self.repo.claim_update(update_id):
            return  # повтор update — идемпотентно пропускаем
        kind, payload = parse_update(update)
        if kind == "message" or kind == "edited_message":
            await self._handle_message(
                payload,
                edited=(kind == "edited_message"),
                update_id=update_id,
                event_at=event_at,
            )
        elif kind == "callback_query":
            await self._handle_callback_query(payload, event_at=event_at, update_id=update_id)

    async def _handle_message(
        self,
        msg: dict,
        edited: bool,
        update_id: int | None = None,
        event_at: datetime | None = None,
    ) -> None:
        from .tg.normalize import message_to_source

        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = chat.get("type", "")
        user = msg.get("from") or {}
        user_id = user.get("id")

        # собственные сообщения бота не храним и не отвечаем на них
        if user_id is not None and self.bot_id is not None and user_id == self.bot_id:
            return
        if not user.get("is_bot", False) and chat_type == "private":
            await self._handle_private(
                msg, chat_id, user, edited, update_id=update_id, event_at=event_at
            )
            return

        # ==== тестовый режим: отдельный чат/топик, команды инициатора ====
        if self.settings.test_mode_enabled and chat_id == self.settings.test_chat_id:
            if not edited:
                await self._handle_test_chat(msg, chat_id, user)
            return
        # /test_* вне тестового режима/чата — как неизвестная команда (не молчание)
        if (msg.get("text") or "").startswith("/test_"):
            await self.api.send_message(
                chat_id,
                "Команды: /start — регистрация. Всё остальное — кнопками.",
                message_thread_id=(msg.get("message_thread_id") or self.settings.target_thread_id),
            )
            return

        from .ingest import target_filter

        if not target_filter(
            chat_id,
            msg.get("message_thread_id"),
            self.settings.target_chat_id,
            self.settings.target_thread_id,
        ):
            return  # чужой чат/топик: не сохраняем
        # Ручные команды (ТЗ C1/D1) обрабатываются ДО сохранения в корпус:
        # сами команды исключаются из корпуса (ТЗ C3).
        if not edited and await self._handle_manual_command(msg, chat_id, user, update_id):
            return
        session = self.repo.active_regular_session()
        if session is None:
            return  # вне сессии бот не наблюдает
        if self.bot_id is None:
            self.bot_id = (await self.api.get_me())["id"]
        source = message_to_source(msg, self.bot_id)
        source.edited = edited
        if user.get("is_bot", False):
            return
        # Сбор ВСЕХ сообщений людей целевого топика непрерывно: никакого
        # семантического отбора и немедленного анализа. Сообщение сохраняется
        # (score — только диагностика), корпус уходит в LLM один раз по
        # расписанию (вт 12:00) в scheduler.run_analysis.
        from .ingest import score_protocol

        score, _reasons = score_protocol(source)
        self.repo.upsert_protocol_message(session.id, source, score, self.clock.now())
        self.repo.log(
            "topic_message_stored",
            f"session={session.id} message_id={source.message_id} score={score:.2f} "
            f"edited={int(edited)} chars={len(source.combined_text() or '')}",
        )

    async def _handle_manual_command(
        self, msg: dict, chat_id: int, user: dict, update_id: int | None
    ) -> bool:
        """Обработать `/analyze`|`/анализ`|`/protocol`|`/протокол` (ТЗ C/D).

        True — сообщение было командой (в корпус не сохраняется). Права: только
        суперадмин по ЧИСЛОВОМУ id (ТЗ C2). Анонимные админы и сообщения от
        имени канала отсекаются. Проверка чата/топика уже выполнена
        вызывающим (target_filter). В тестовом режиме команда недоступна.
        """
        text = msg.get("text") or msg.get("caption") or ""
        parsed = parse_manual_command(text, self.bot_username)
        if parsed is None:
            return False
        if self.settings.test_only:
            return True  # в тестовом режиме недельные команды выключены
        cmd, sid = parsed
        # Анонимный администратор / от имени канала: нет from.id или есть
        # sender_chat — это не личность суперадмина (ТЗ C2).
        sender_chat = msg.get("sender_chat")
        is_anonymous = msg.get("is_automatic_forward") or sender_chat is not None
        if is_anonymous or user.get("id") is None:
            return True
        if self.settings.admin_user_id is None or user.get("id") != self.settings.admin_user_id:
            # Отказ без обращения к ИИ: обычный участник не получает доступа.
            await self.api.send_message(
                chat_id,
                "Команда доступна только суперадминистратору.",
                message_thread_id=msg.get("message_thread_id"),
            )
            return True
        if cmd == "analyze":
            await self._run_analyze_command(chat_id, msg, update_id, sid)
        else:
            await self._run_protocol_command(chat_id, msg, sid)
        return True

    async def _run_analyze_command(
        self, chat_id: int, msg: dict, update_id: int | None, session_id: int | None
    ) -> None:
        """Ручной анализ (ТЗ C4–C7): короткое уведомление о результате в топик."""
        from .scheduler import (
            ANALYSIS_ALREADY_RUNNING_TEXT,
            ANALYSIS_NO_PROTOCOL_TEXT,
            ANALYSIS_STRUCTURE_ERROR_TEXT,
        )

        thread = msg.get("message_thread_id")
        result = await self.flow.manual_analysis(
            self.clock.now(),
            trigger_update_id=int(update_id or 0),
            session_id=session_id,
        )
        outcome = result.get("outcome")
        if outcome == "running":
            text = ANALYSIS_ALREADY_RUNNING_TEXT
        elif outcome == "no_corpus":
            text = ANALYSIS_NO_PROTOCOL_TEXT
        elif outcome == "failed":
            text = "Ошибка анализа: " + (result.get("reason") or ANALYSIS_STRUCTURE_ERROR_TEXT)
        else:
            text = self._analysis_result_text(result)
        await self.api.send_message(chat_id, text, message_thread_id=thread)

    @staticmethod
    def _analysis_result_text(result: dict) -> str:
        """Короткое сообщение о результате анализа (ТЗ C7)."""
        return (
            "Анализ завершён\n\n"
            f"Вопросов всего: {int(result.get('questions') or 0)}.\n"
            f"Новых задач: {int(result.get('tasks') or 0)}.\n"
            f"Новых вопросов повестки: {int(result.get('decisions') or 0)}.\n"
            f"Новых обсуждений: {int(result.get('discussions') or 0)}.\n"
            f"Рассылок: {int(result.get('polls') or 0)}.\n"
            f"Требуют проверки: {int(result.get('unverified') or 0)}."
        )

    async def _run_protocol_command(self, chat_id: int, msg: dict, session_id: int | None) -> None:
        """Ручной протокол (ТЗ D): публикация в целевой топик, без LLM."""
        from .scheduler import ANALYSIS_STRUCTURE_ERROR_TEXT, NO_QUESTIONS_TEXT

        thread = msg.get("message_thread_id")
        result = await self.flow.manual_protocol(self.clock.now(), session_id=session_id)
        outcome = result.get("outcome")
        if outcome == "no_questions":
            await self.api.send_message(chat_id, NO_QUESTIONS_TEXT, message_thread_id=thread)
        elif outcome == "failed":
            await self.api.send_message(
                chat_id,
                "Протокол не составлен: " + (result.get("reason") or ANALYSIS_STRUCTURE_ERROR_TEXT),
                message_thread_id=thread,
            )
        # успешная публикация идёт самим документом — отдельное сообщение не нужно

    async def _handle_test_chat(self, msg: dict, chat_id: int, user: dict) -> None:
        """Сообщения в тестовом чате: приём протокола + команды инициатора.

        Тестовый топик полностью изолирован от основного: протоколы тестового
        чата сохраняются только в тестовую сессию, публикации идут туда же.
        """
        text = msg.get("text") or msg.get("caption") or ""
        user_id = user.get("id")

        # команды инициатора — только в тестовом чате и только ему
        if text.startswith("/test_") and user_id == self.settings.test_initiator_id:
            await self._handle_test_command(text, chat_id, user_id)
            return
        # посторонний / чужие команды в тестовом чате — стандартный ответ в тестовый топик
        if text.startswith("/"):
            await self.api.send_message(
                chat_id,
                "Команды: /start — регистрация. Всё остальное — кнопками.",
                message_thread_id=self.settings.test_thread_id,
            )
            return

        # протокол: только тестовый топик
        msg_thread = msg.get("message_thread_id")
        if self.settings.test_thread_id is not None and msg_thread != self.settings.test_thread_id:
            return
        if self.bot_id is None:
            self.bot_id = (await self.api.get_me())["id"]
        from .ingest import score_protocol
        from .tg.normalize import message_to_source

        source = message_to_source(msg, self.bot_id)
        score, _reasons = score_protocol(source)
        session = await self.flow.test_ensure_session(self.clock.now())
        self.repo.upsert_protocol_message(session.id, source, score, self.clock.now())
        self.repo.log("test_protocol_stored", f"session={session.id} score={score:.2f}")

    async def _handle_private(
        self,
        msg: dict,
        chat_id: int,
        user: dict,
        edited: bool,
        *,
        update_id: int | None = None,
        event_at: datetime | None = None,
    ) -> None:
        if edited:
            return  # правки в личке не меняют ответы
        full_text = msg.get("text") or msg.get("caption") or ""
        text = msg.get("text") or ""
        user_id = user.get("id")
        user_msg_id = msg.get("message_id")
        if self.yougile is not None and user_id is not None and full_text.lstrip().startswith("/"):
            self.yougile.reset_focus(int(user_id), update_id=update_id, event_at=event_at)
        if full_text.startswith("/start"):
            # prev_mid читаем ДО handle_start: тот вызывает set_ui_state(..., None),
            # затирая прежний message_id — после него edit-цель уже потеряна.
            # Цель edit — ТОЛЬКО прежнее UI-сообщение (welcome/меню). Сообщение
            # опроса (poll_delivery) не редактируем в welcome: реальный баг —
            # опрос пользователя заменялся приветствием.
            st = self.repo.get_ui_state(user_id) if user_id else {}
            prev_mid = st.get("message_id")
            screen, is_main = await self.controller.handle_start(user, chat_id)
            # состояние контроллер уже записал сам (set_ui_state); повторно
            # не перетираем: передаём фактическое состояние для фиксации ID
            state = self.repo.get_ui_state(user_id).get("screen") if user_id else None
            now_msk = event_at or self.clock.now()
            pilot_start = bool(
                self.yougile is not None
                and user_id is not None
                and self.yougile.start_screen_enabled(int(user_id), now=now_msk)
            )
            if pilot_start:
                # Контур B — единственный источник истины меню для допущенного
                # участника; legacy-экран «Твоих вопросов нет» не показываем.
                await self.yougile.show_start(
                    int(user_id),
                    now_msk,
                    update_id=update_id,
                    force_new=True,
                )
            else:
                # активные вопросы: показываем опрос; предпочтительно edit
                # прежнего UI-сообщения, при невозможности — новое сообщение,
                # и новый ID сохраняется (state уже записан контроллером)
                await self._send_screen(chat_id, screen, user_id, state=state, edit_message_id=prev_mid)
            # служебное сообщение пользователя (/start) удалено ПОСЛЕ успешной
            # обработки (private only, «единственное сообщение в личке»)
            if user_msg_id is not None:
                with contextlib.suppress(Exception):
                    await self.api.delete_message(chat_id, user_msg_id)
            await self._check_membership(user_id)
            return
        if full_text.startswith("/test_"):
            await self._handle_test_command(full_text, chat_id, user_id)
            if user_msg_id is not None:
                with contextlib.suppress(Exception):
                    await self.api.delete_message(chat_id, user_msg_id)
            return
        if full_text.startswith("/"):
            await self._send_unknown_command(chat_id, user_id)
            if user_msg_id is not None:
                with contextlib.suppress(Exception):
                    await self.api.delete_message(chat_id, user_msg_id)
            return
        if (
            self.yougile is not None
            and text
            and await self.yougile.handle_text(
                user_id,
                chat_id,
                text,
                event_at or self.clock.now(),
                update_id=update_id,
            )
        ):
            if user_msg_id is not None:
                with contextlib.suppress(Exception):
                    await self.api.delete_message(chat_id, user_msg_id)
            return
        if self.yougile is not None and user_id is not None:
            # переход к основному контроллеру (в т.ч. подпись к медиа,
            # команды с ведущим пробелом) снимает ожидание комментария
            self.yougile.reset_focus(int(user_id), update_id=update_id, event_at=event_at)
        result = await self.controller.handle_text(
            user_id, chat_id, full_text, message_id=msg.get("message_id")
        )
        await self._apply_text_result(user_id, chat_id, result, msg.get("message_id"))

    def _yougile_owned_screen(
        self, user_id: int | None, message_id: int | None
    ) -> bool:
        """Текущее сообщение является экраном пилота или его админки."""
        if self.yougile is None or user_id is None or message_id is None:
            return False
        from .ui_owner import owner as _owner

        own = _owner(self.repo, int(user_id))
        if not own or not own.get("message_id"):
            return False
        if int(own["message_id"]) != int(message_id):
            return False
        kind = str(own.get("kind") or "")
        return kind.startswith("yougile:") or kind.startswith("legacy:admin")

    async def _handle_callback_query(
        self,
        cq: dict,
        event_at: datetime | None = None,
        update_id: int | None = None,
    ) -> None:
        user_id = (cq.get("from") or {}).get("id")
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        message_id = msg.get("message_id")
        data = cq.get("data") or ""
        cq_id = cq.get("id")
        # дедуп answer действует в пределах обработки одного callback
        # (контроллер и App отвечают через общий набор — ровно один answer);
        # новый update с тем же id отвечает заново, повтор той же обработки — нет
        self._answered_cqs.discard(cq_id or "")
        # ДОЛГОВЕЧНАЯ регистрация нажатия (processed_callbacks, переживает
        # рестарт): запись 'pending' фиксирует, что событие ПРИНЯТО, но НЕ что
        # действие ПРИМЕНЕНО. Повторная доставка того же callback_query.id:
        # - 'done'  -> действие уже выполнено, повтор НЕ меняет состояние;
        # - 'pending' (процесс убит после регистрации, до результата) ->
        #   обработка восстанавливается, эффекты идемпотентны по версии вопроса.
        # Ключ — id нажатия: Telegram выдаёт новый id на каждое реальное нажатие.
        if not self.repo.claim_callback(cq_id):
            self.repo.log("callback_duplicate", f"callback_id={cq_id} user={user_id} data={data}")
            # Действие уже применено: не мутируем повторно, но гасим «часики»
            # на кнопке (answerCallbackQuery). Для устаревшего query это даёт
            # «query is too old» — _answer обрабатывает это штатно (info-лог).
            await self._answer(cq_id, "Уже обработано")
            return
        # 0.2.2: единственный канонический экран. Старые кнопки не мутируют
        # данные и не редактируют устаревшее сообщение выше актуального.
        pilot_cb = self.yougile is not None and self.yougile.is_own_callback(data)
        if pilot_cb and user_id is not None and message_id is not None:
            from .ui_owner import owner as _owner

            own = _owner(self.repo, int(user_id))
            have_owner = bool(own and own.get("message_id"))
            outside_window = chat_id != user_id
            stale = outside_window or (
                have_owner and int(own["message_id"]) != int(message_id)
            )
            if stale:
                from .ui_owner import retire as _retire_ui

                await self._answer(cq_id, "⏳ Эти кнопки устарели")
                await _retire_ui(self.api, int(user_id), [int(message_id)])
                if (
                    not outside_window
                    and have_owner
                    and str(own.get("kind") or "").startswith("yougile:")
                ):
                    try:
                        await self.yougile.restore_current(
                            int(user_id),
                            event_at or self.clock.now(),
                            message_id=int(own["message_id"]),
                        )
                    except Exception:
                        log.exception("актуализация канонического экрана не удалась")
                self.repo.finish_callback(cq_id)
                return
        if user_id is not None and chat_id == user_id and message_id is not None:
            from .ui_owner import owner as _owner
            from .ui_owner import retire as _retire_ui

            own = _owner(self.repo, int(user_id))
            stale = False
            have_owner = bool(own and own.get("message_id"))
            if have_owner:
                stale = int(own["message_id"]) != int(message_id)
            if stale:
                await self._answer(cq_id, "⏳ Эти кнопки устарели")
                await _retire_ui(self.api, int(user_id), [int(message_id)])
                own = _owner(self.repo, int(user_id))
                if (
                    own
                    and own.get("message_id")
                    and str(own.get("kind") or "").startswith("yougile:")
                    and self.yougile is not None
                ):
                    try:
                        await self.yougile.restore_current(
                            int(user_id),
                            event_at or self.clock.now(),
                            message_id=int(own["message_id"]),
                        )
                    except Exception:
                        log.exception("актуализация канонического экрана не удалась")
                self.repo.finish_callback(cq_id)
                return
        if self.yougile is not None and self.yougile.is_own_callback(data):
            try:
                await self.yougile.handle_callback(
                    cq_id,
                    user_id,
                    chat_id,
                    message_id,
                    data,
                    event_at or self.clock.now(),
                    update_id=update_id,
                )
            except Exception:
                log.exception("сбой callback пилота YouGile")
                with contextlib.suppress(Exception):
                    self.repo.release_callback(cq_id)
                await self._answer(cq_id, "Ошибка, попробуйте ещё раз")
                # update не должен стать done: очередь повторит его после рестарта
                raise
            self.repo.finish_callback(cq_id)
            return
        if (
            self.yougile is not None
            and user_id is not None
            and (
                data == "hp"
                or data == "mn"
                or (data.startswith("qs") and (len(data) == 2 or data[2:].isdigit()))
            )
            and (
                self.yougile.start_screen_enabled(
                    int(user_id), now=event_at or self.clock.now()
                )
                or self._yougile_owned_screen(int(user_id), message_id)
            )
        ):
            # прежние кнопки «Мои вопросы»/«Главное»/«Как это работает» ведут
            # в новый единый список активного плана, а не в legacy-модель.
            # Возврат из админки между циклами не должен уводить в legacy:
            # владение сообщением важнее окна рассылки, а вне окна доступна
            # актуальная справка (единственный экран пилота без замороженного плана).
            now_cb = event_at or self.clock.now()
            in_window = self.yougile.start_screen_enabled(int(user_id), now=now_cb)
            if data == "hp":
                view_kind = "help"
            elif data.startswith("qs") and in_window:
                view_kind = "list"
            elif data == "mn" and in_window:
                view_kind = "menu"
            else:
                view_kind = "help"
            try:
                await self._answer(cq_id, None)
                await self.yougile.show_start(
                    int(user_id),
                    now_cb,
                    update_id=update_id,
                    view_kind=view_kind,
                    message_id=int(message_id) if message_id is not None else None,
                )
            except Exception:
                log.exception("сбой перехода legacy-кнопки в UI пилота")
                with contextlib.suppress(Exception):
                    self.repo.release_callback(cq_id)
                raise
            self.repo.finish_callback(cq_id)
            return
        try:
            decode_cb(data)
        except ValueError:
            # неизвестная кнопка: мутаций нет — фиксируем как завершённую
            self.repo.finish_callback(cq_id)
            await self._answer(cq_id, "Неизвестная кнопка")
            return
        if self.yougile is not None and user_id is not None:
            # Вход в админку с экрана пилота: legacy-контроллер проверяет
            # актуальность message_id по своему ui_state. Синхронизируем
            # указатель на текущее сообщение, не меняя проверку прав:
            # не-админа контроллер всё равно отклонит сам.
            if (
                data == "am"
                and message_id is not None
                and (
                    self.yougile.start_screen_enabled(
                        int(user_id), now=event_at or self.clock.now()
                    )
                    or self._yougile_owned_screen(int(user_id), message_id)
                )
            ):
                self.repo.set_ui_state(int(user_id), chat_id, int(message_id), {"s": "main"})
            # снимаем ожидание комментария ДО переключения основного экрана:
            # отмена/таймаут контроллера не оставляет старый фокус
            self.yougile.reset_focus(int(user_id), update_id=update_id, event_at=event_at)
        try:
            result = await self.controller.handle_callback(
                user_id, chat_id, message_id, data, cq_id
            )
        except Exception:
            log.exception("сбой callback %s", data)
            # результат НЕ сохранён: снимаем регистрацию, чтобы повтор после
            # рестарта не считал действие выполненным (эффекты идемпотентны)
            with contextlib.suppress(Exception):
                self.repo.release_callback(cq_id)
            await self._answer(cq_id, "Ошибка, попробуйте ещё раз")
            return
        try:
            await self._apply_cb_result(chat_id, message_id, user_id, cq_id, result)
        except Exception:
            log.exception("применение результата callback %s не удалось", data)
            with contextlib.suppress(Exception):
                self.repo.release_callback(cq_id)
            raise
        # Эффекты сохранены: только теперь нажатие считается применённым —
        # повторная доставка этого же callback_query.id больше ничего не меняет.
        self.repo.finish_callback(cq_id)

    async def _apply_cb_result(self, chat_id, message_id, user_id, cq_id, result) -> None:
        # экран и ответ на callback контроллер применяет сам через порт;
        # приложению остаётся доставка личных уведомлений и личных экранов
        for uid, text in result.dm:
            try:
                await self.api.send_message(uid, text)
                self.repo.set_member_dm_ok(uid, True)
            except TelegramError as exc:
                log.warning("личное уведомление %s не доставлено: %s", uid, exc)
                self.repo.upsert_poll_delivery(
                    self._active_session_id(), uid, "no_dm", error=str(exc)
                )
        await self._deliver_dm_screens(result.dm_screens)
        await self._apply_restores(result.restore)
        if not result.answered:
            await self._answer(cq_id, result.alert)

    async def _deliver_dm_screens(self, dm_screens: list[tuple[int, object]]) -> None:
        """Новые экраны в личку другим пользователям (K12/U17): экран вопроса
        показывается в ЕДИНСТВЕННОМ актуальном UI-сообщении получателя — edit
        по ui_state; новое сообщение только если редактировать нечего, его ID
        фиксируется в ui_state получателя (контроллер записал экран с
        message_id=None). Отметка доступности лички."""
        for uid, screen in dm_screens or []:
            from .ui.controller import _is_not_modified, keyboard_of

            st = self.repo.get_ui_state(uid)
            mid = st.get("message_id")
            if mid:
                try:
                    await self.api.edit_message_text(uid, mid, screen.text, keyboard_of(screen))
                    self.repo.set_member_dm_ok(uid, True)
                    continue
                except TelegramError as exc:
                    if _is_not_modified(exc):
                        # экран уже показан: состояние контроллер уже записал
                        continue
                    log.info("edit личного экрана %s не удался (%s): новое сообщение", mid, exc)
            try:
                msg = await self.api.send_message(uid, screen.text, keyboard_of(screen))
            except TelegramError as exc:
                log.warning("личный экран %s не доставлен: %s", uid, exc)
                continue
            new_mid = msg["message_id"]
            self.repo.set_member_dm_ok(uid, True)
            st = self.repo.get_ui_state(uid)
            # контроллер записал screen-состояние с message_id=None: вписываем
            # фактический ID отправленного сообщения
            if not st.get("message_id"):
                self.repo.set_ui_state(uid, uid, new_mid, st.get("screen") or {"s": "main"})

    async def _apply_restores(self, restore: list[tuple[int, object]]) -> None:
        """Восстановление обычных экранов прочим получателям закрытого whois-запроса (§29.4).

        edit по сохранённому message_id получателя; при сбое — новое сообщение
        с записью его ID (экран не должен потеряться)."""
        for uid, screen in restore or []:
            from .ui.controller import keyboard_of

            st = self.repo.get_ui_state(uid)
            mid = st.get("message_id")
            if mid is not None:
                try:
                    await self.api.edit_message_text(uid, mid, screen.text, keyboard_of(screen))
                    continue
                except TelegramError as exc:
                    if "not modified" in str(exc).lower():
                        continue
                    log.info("восстановление экрана %s edit не удался: %s", uid, exc)
            try:
                msg = await self.api.send_message(uid, screen.text, keyboard_of(screen))
            except TelegramError as exc:
                log.warning("восстановление экрана %s не доставлено: %s", uid, exc)
                continue
            self.repo.set_ui_state(uid, uid, msg["message_id"], st.get("screen") or {"s": "main"})

    async def _apply_text_result(self, user_id, chat_id, result, user_msg_id) -> None:
        # контроллер сам редактирует экран и удаляет ввод через порт
        return

    # ==== ручной тестовый режим ====
    async def _send_unknown_command(self, chat_id: int, user_id: int | None) -> None:
        """Ответ на неизвестную команду в личке: экраном (edit текущего UI-
        сообщения), а не новым сообщением — иначе в личке накапливаются экраны.
        Если ui_state пуст, _send_screen отправит новое сообщение и запишет ID."""
        from .domain import Btn, Screen

        screen = Screen(
            "Команды: /start — регистрация. Всё остальное — кнопками.",
            ((Btn("◀️ Главное", "mn"),),),
        )
        st = self.repo.get_ui_state(user_id) if user_id else {}
        await self._send_screen(
            chat_id,
            screen,
            user_id,
            state=st.get("screen") or {"s": "main"},
            edit_message_id=st.get("message_id"),
        )

    async def _handle_test_command(self, text: str, chat_id: int, user_id: int | None) -> None:
        """/test_start и /test_finish: только настроенный тестовый чат + инициатор.

        При выключенном тестовом режиме команда выглядит как неизвестная —
        в обычном чате коммуны она недоступна вовсе. Ответы всегда идут в
        тестовый топик (message_thread_id), а не в General.

        /test_start НЕ ждёт LLM: долгий анализ — фоновая задача вне очереди
        пользователя (иначе личные callbacks инициатора стояли бы за сетевым
        ожиданием десятки секунд — живой дефект 12.11.2026). Команда отвечает
        мгновенно; завершение/ошибка анализа придут отдельным сообщением в
        тестовый топик. Повторная команда получает «уже выполняется».
        """
        s = self.settings
        thread = s.test_thread_id
        if not s.test_mode_enabled or chat_id != s.test_chat_id or user_id != s.test_initiator_id:
            await self.api.send_message(
                chat_id, "Команды: /start — регистрация. Всё остальное — кнопками."
            )
            return
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/test_start":
            await self._test_start_command(chat_id, user_id)
            return
        try:
            if cmd == "/test_finish":
                reply = await self.flow.test_finish(user_id, self.clock.now())
            else:
                reply = "Неизвестная тестовая команда. Доступны: /test_start, /test_finish"
        except Exception as exc:
            log.exception("тестовая команда %s не удалась", cmd)
            reply = f"Ошибка тестовой команды: {exc}"
        # ответ строго в тестовый топик (реальный дефект: reply уходил в General)
        await self.api.send_message(chat_id, reply, message_thread_id=thread)

    async def _test_start_command(self, chat_id: int, user_id: int) -> None:
        """/test_start: мгновенный статус + фоновый анализ (одна задача на сессию)."""
        s = self.settings
        try:
            status = await self.flow.test_start(user_id, self.clock.now())
        except Exception as exc:
            log.exception("/test_start подготовка не удалась")
            await self.api.send_message(
                chat_id,
                f"Ошибка тестовой команды: {exc}",
                message_thread_id=s.test_thread_id,
            )
            return
        if status != "started":
            # «не найден протокол» / «уже проанализирована» / «уже выполняется»
            await self.api.send_message(chat_id, status, message_thread_id=s.test_thread_id)
            return
        sid = self.repo.test_session().id
        task = asyncio.create_task(self.flow.run_test_analysis_detached(sid, self.clock.now()))
        self._test_analysis_tasks[sid] = task

        def _cleanup(t: asyncio.Task) -> None:
            if self._test_analysis_tasks.get(sid) is t:
                del self._test_analysis_tasks[sid]

        task.add_done_callback(_cleanup)
        await self.api.send_message(
            chat_id,
            "⏳ Анализ протокола запущен — уведомлю в этом топике по завершении.",
            message_thread_id=s.test_thread_id,
        )

    async def _send_screen(
        self,
        chat_id: int,
        screen: Screen,
        user_id: int | None,
        state: dict | None = None,
        edit_message_id: int | None = None,
    ) -> None:
        """Показать экран «бота как приложения»: edit существующего сообщения,
        новое — только когда редактировать нечего. При фолбэке на новое
        сообщение старое удаляется (≤48 ч), иначе у него снимается клавиатура."""
        from .ui.controller import keyboard_of

        kb = keyboard_of(screen)
        if edit_message_id:
            try:
                msg = await self.api.edit_message_text(chat_id, edit_message_id, screen.text, kb)
                if user_id:
                    self.repo.set_ui_state(
                        user_id, chat_id, edit_message_id, state or {"s": "main"}
                    )
                    from .ui_owner import claim as _claim_ui

                    _claim_ui(
                        self.repo,
                        int(user_id),
                        int(edit_message_id),
                        f"legacy:{(state or {}).get('s') or 'main'}",
                    )
                return
            except TelegramError as exc:
                from .ui.controller import _is_not_modified

                if not _is_not_modified(exc):
                    log.warning(
                        "edit экрана не удался (%s): отправляю новым сообщением",
                        exc.description,
                    )
            except Exception:
                log.exception("edit экрана не удался: отправляю новым сообщением")
            # старое сообщение больше не актуально: удаляем (48-часовой лимит
            # Telegram может не позволить — тогда снимаем клавиатуру)
            try:
                await self.api.delete_message(chat_id, edit_message_id)
            except Exception:
                with contextlib.suppress(Exception):
                    edit_kb = getattr(self.api, "edit_message_reply_markup", None)
                    if edit_kb is not None:
                        await edit_kb(chat_id, edit_message_id, None)
        msg = await self.api.send_message(chat_id, screen.text, kb)
        from .ui_owner import claim as _claim_ui
        from .ui_owner import known_message_ids
        from .ui_owner import retire as _retire_ui

        old_ids = known_message_ids(self.repo, int(user_id), exclude=int(msg["message_id"])) if user_id else []
        if user_id:
            self.repo.set_ui_state(user_id, chat_id, msg["message_id"], state or {"s": "main"})
            _claim_ui(
                self.repo,
                int(user_id),
                int(msg["message_id"]),
                f"legacy:{(state or {}).get('s') or 'main'}",
            )
        if old_ids:
            await _retire_ui(self.api, int(user_id), old_ids, current=int(msg["message_id"]))

    async def _answer(self, cq_id: str | None, alert: str | None) -> None:
        if not cq_id or cq_id in self._answered_cqs:
            return
        self._answered_cqs.add(cq_id)
        try:
            await self.api.answer_callback_query(cq_id, alert)
        except TelegramError as exc:
            from .tg.api import is_expired_callback_error

            if is_expired_callback_error(exc):
                log.info("callback %s истёк, ответ не доставлен: %s", cq_id, exc)
            else:
                log.warning("answerCallbackQuery не удался: %s", exc)
        except Exception:
            log.exception("answerCallbackQuery: неожиданная ошибка")

    async def _check_membership(self, user_id: int) -> None:
        if self.settings.target_chat_id is None:
            return
        try:
            info = await self.api.get_chat_member(self.settings.target_chat_id, user_id)
            self.repo.set_member_group_flag(
                user_id, info.get("status") in ("member", "administrator", "creator")
            )
        except TelegramError as exc:
            log.info("не удалось проверить членство %s: %s", user_id, exc)

    def _active_session_id(self) -> int | None:
        s = self.repo.active_regular_session()
        return s.id if s else None


def validate_startup(settings: Settings) -> None:
    """Предохранители запуска рабочей службы (без сети и побочных эффектов).

    Вынесено из main() для тестируемости: проверяет, что настроены Telegram и
    суперадмин. Без SECRETARY_ADMIN_USER_ID служба НЕ запускается — открытого
    режима (саморегистрация = доступ) больше нет, допускать участников некому.
    """
    if not settings.telegram_ready:
        raise SystemExit(
            "Не заданы SECRETARY_BOT_TOKEN / SECRETARY_TARGET_CHAT_ID / SECRETARY_TARGET_THREAD_ID — "
            "заполните .env (см. .env.example)"
        )
    if settings.admin_user_id is None:
        raise SystemExit(
            "Не задан SECRETARY_ADMIN_USER_ID — рабочая служба не запускается. "
            "Открытого режима (саморегистрация = доступ) больше нет: без суперадмина "
            "допускать участников некому. Укажите технический ID владельца бота "
            "(см. .env.example) и повторите запуск."
        )
    if not settings.live_confirmed:
        raise SystemExit(
            "Безопасный режим: установите SECRETARY_LIVE=yes, чтобы запустить бота вживую"
        )


def main() -> None:
    """Точка входа реального запуска. Без токена/конфигурации не стартует."""
    from .config import ConfigError

    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        raise SystemExit(f"Ошибка конфигурации: {exc}") from None
    validate_startup(settings)
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # токен бота часть URL каждого запроса: httpx на INFO пишет URL в лог — глушим
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    import httpx

    from .storage import backup_db, connect

    # резервная копия до открытия базы: миграция добавит колонки
    try:
        bak = backup_db(settings.db_path)
        if bak is not None:
            log.info("резервная копия БД: %s", bak)
    except Exception:
        log.exception("резервная копия не удалась (продолжаю без неё)")
    api = BotApi(settings.bot_token, http=httpx.AsyncClient(timeout=httpx.Timeout(65)))
    repo = Repo(connect(settings.db_path))
    try:
        llm = create_llm(settings)
    except Exception as exc:
        raise SystemExit(f"LLM не настроена: {exc}") from None
    app = App(settings, repo, api, SystemClock(), llm)
    asyncio.run(app.run())


if __name__ == "__main__":  # pragma: no cover
    main()
