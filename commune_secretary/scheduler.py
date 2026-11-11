"""Машина недельного цикла. Все переходы идемпотентны и восстанавливаются после перезапуска.

Границы (MSK): старт цикла вт 22:00 -> напоминание ср 06:00 -> анализ вт 12:00 ->
опросы и ответы до вт 21:30 -> снимок и публикация в 21:30 -> закрытие сессии.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from .clock import CycleBounds, compute_cycle
from .config import Settings
from .domain import (
    Category,
    Question,
    Session,
    SessionState,
    SourceMessage,
    Status,
)
from .llm.base import LLMClient, LLMError, members_to_refs
from .storage import Repo, snapshot_questions

log = logging.getLogger("secretary.scheduler")

REMINDER_TEXT = "Пришлите протокол собрания в чат"
NO_PROTOCOL_TEXT = (
    "Протокол собрания не поступил — вопросов нет, ничего не рассылаю. "
    "Присылайте протокол после следующего собрания, сессия начнётся заново."
)


class SessionFlow:
    """Все изменения сессий. Ни один шаг не выполняется дважды благодаря флагам."""

    def __init__(self, repo: Repo, clock, llm: LLMClient, api, settings: Settings):
        self.repo = repo
        self.clock = clock
        self.llm = llm
        self.api = api
        self.settings = settings

    # ==== точка входа планировщика ====
    async def tick(self, now: datetime) -> None:
        bounds = compute_cycle(now, self.settings.tz)
        try:
            await self._close_stale(now)
        except Exception:
            log.exception("закрытие прошедшей сессии не удалось (повторится)")
        try:
            session = await self.ensure_session(now, bounds)
            if session is not None:
                await self._scheduled_steps(session, now, bounds)
        except Exception:
            log.exception("шаги текущей сессии не удались")
        try:
            await self._flush_outbox()
        except Exception:
            log.exception("доставка outbox не удалась (повторится)")

    async def ensure_session(
        self, now: datetime, bounds: CycleBounds | None = None
    ) -> Session | None:
        bounds = bounds or compute_cycle(now, self.settings.tz)
        if bounds.gap_after_deadline(now):
            return None  # вторник 21:30–22:00: между сессиями
        session = self.repo.find_session_by_cycle(bounds.start)
        if session is None:
            session = self.repo.create_session(
                bounds.start, bounds.end, SessionState.AWAITING_PROTOCOL, now
            )
            self.repo.log("session_created", f"id={session.id} start={bounds.start.isoformat()}")
        return session

    async def _close_stale(self, now: datetime) -> None:
        """Сессии, чей дедлайн прошёл (например, после перезапуска)."""
        s = self.repo.active_regular_session()
        if s is not None and now >= s.cycle_end:
            await self._close_and_publish(s, now)

    async def _scheduled_steps(self, session: Session, now: datetime, bounds: CycleBounds) -> None:
        session = self.repo.get_session(session.id) or session  # свежие флаги
        if session.state in (SessionState.CLOSED, SessionState.CLOSED_NO_PROTOCOL):
            return
        if now >= bounds.deadline:
            await self._close_and_publish(session, now)
            return
        if session.state == SessionState.AWAITING_PROTOCOL:
            candidate = self._protocol_candidate(session)
            need_analysis = session.analysis_done or (
                now >= bounds.analysis_at and candidate is not None
            )
            if need_analysis and not session.analysis_done:
                await self.run_analysis(session, now)
                return
            if (
                not need_analysis
                and now >= bounds.reminder_at
                and not session.reminder_sent
                and candidate is None
            ):
                await self._send_reminder(session)
        elif session.state == SessionState.COLLECTING:
            await self._retry_polls(session)

    # ==== протокол ====
    def _protocol_candidate(self, session: Session) -> dict | None:
        from .ingest import select_protocol

        # после анализа основной протокол зафиксирован: смена кандидата
        # рассинхронизировала бы вопросы и документ
        return select_protocol(
            self.repo.list_protocol_messages(session.id),
            fixed_message_id=session.protocol_message_id if session.analysis_done else None,
        )

    async def on_protocol_saved(self, session: Session, msg: SourceMessage) -> None:
        """Сокращённый цикл: протокол поступил после 12:00 — анализ сразу (идемпотентно)."""
        bounds = compute_cycle(self.clock.now(), self.settings.tz)
        now = self.clock.now()
        if self.clock.now() >= session.cycle_end:
            return
        fresh = self.repo.get_session(session.id)
        if fresh is None or fresh.analysis_done or fresh.state != SessionState.AWAITING_PROTOCOL:
            return
        if now >= bounds.analysis_at and self._protocol_candidate(fresh):
            await self.run_analysis(fresh, now)

    # ==== анализ протокола ====
    async def run_analysis(self, session: Session, now: datetime) -> dict:
        """Разбор протокола -> вопросы -> личные опросы. Повторный вызов ничего не меняет.

        Устойчив к частичному выполнению: если вопросы вставлены, а состояние
        не сменилось (краш между шагами), при следующем вызове анализ
        завершается — существующие вопросы не дублируются, недостающие
        добавляются, состояние переводится в COLLECTING и опросы рассылаются.
        """
        session = self.repo.get_session(session.id) or session
        if session.analysis_done:
            return {"created": 0, "skipped": "already_done"}
        candidate = self._protocol_candidate(session)
        if candidate is None:
            return {"created": 0, "skipped": "no_protocol"}
        payload = candidate["payload"]
        text = payload.get("text") or payload.get("doc_text") or ""
        if not text.strip():
            return {"created": 0, "skipped": "empty"}

        from .llm.base import Block
        from .llm.mock import MockLLM
        from .parser import extract_blocks

        blocks = extract_blocks(text)
        members = self.repo.list_members()
        refs = members_to_refs(members)
        llm_mode = self.llm.mode
        llm = self.llm
        try:
            result = await llm.classify_blocks(
                [Block(index=b.index, text=b.text, heading=b.heading) for b in blocks], refs
            )
        except LLMError as exc:
            log.error(
                "LLM недоступна (%s); применяю детерминированный MockLLM — ПОДМЕНА ЯВНАЯ, не тихая",
                exc,
            )
            llm = MockLLM()
            llm_mode = "mock_fallback"
            result = await llm.classify_blocks(
                [Block(index=b.index, text=b.text, heading=b.heading) for b in blocks], refs
            )

        items = {i.block: i for i in result.items}
        # идемпотентная вставка: (session_id, local_no) уникален, дубль не создаётся
        existing_local = {q.local_no for q in self.repo.list_questions(session.id)}
        created = 0
        local_no = 0
        for b in blocks:
            item = items.get(b.index)
            if item is None:
                continue  # шапка/прочее — в документ попадут без маркера
            local_no += 1
            if local_no in existing_local:
                continue  # уже вставлены до сбоя — не дублируем
            category = item.category
            if category == Category.TASK:
                status = Status.NO_ANSWER
                assignee_id, assignee_name = self._resolve_assignee(
                    item.owner, item.owner_candidates, members
                )
            else:
                # упоминание человека в решении/обсуждении — НЕ назначение
                # (см. ТЗ); имя сохраняем как owner_guess для протокола
                status = (
                    Status.NEEDS_DECISION if category == Category.DECISION else Status.DISCUSSION
                )
                assignee_id, assignee_name = None, None
            self.repo.insert_question(
                session.id,
                local_no,
                source_anchor=f"block:{b.index}",
                source_text=b.text,
                category=category,
                assignee_id=assignee_id,
                assignee_name=assignee_name,
                owner_guess=item.owner,
                owner_confidence=item.confidence,
                llm_notes=item.notes,
                at=now,
                status=status,
            )
            created += 1
        self.repo.update_session(
            session.id,
            analysis_done=True,
            state=SessionState.COLLECTING,
            llm_mode=llm_mode,
            protocol_message_id=candidate["message_id"],
            protocol_chat_id=candidate["chat_id"],
        )
        self.repo.log(
            "analysis_done",
            f"session={session.id} blocks={len(blocks)} questions={created} llm={llm_mode} model={result.model}",
        )
        await self._send_polls(self.repo.get_session(session.id) or session)
        return {"created": created, "model": result.model}

    def _resolve_assignee(
        self, owner: str | None, candidates: list[str], members
    ) -> tuple[int | None, str | None]:
        if not owner:
            return None, None
        from .matcher import match_name

        refs = members_to_refs(members)
        pool = [owner, *candidates]
        for name in pool:
            ref = match_name(name, refs)
            if ref is not None:
                for m in members:
                    if m.display_name == ref.display_name:
                        return m.tg_user_id, m.display_name
        return None, owner  # исполнитель не зарегистрирован — храним имя как есть

    # ==== рассылка опросов ====
    async def _send_polls(self, session: Session) -> None:
        from .ui import screens

        questions = self.repo.list_questions(session.id)
        for member in self.repo.list_members():
            mine = [
                q
                for q in questions
                if q.assignee_id == member.tg_user_id
                and q.category == Category.TASK
                and not q.not_task
            ]
            if not mine:
                continue
            screen = screens.main_screen(
                member.display_name,
                self._stats(mine),
                session_active=True,
            )
            await self._deliver_screen(session, member.tg_user_id, screen)

    @staticmethod
    def _stats(mine: list[Question]) -> dict:
        answered = [q for q in mine if q.status != Status.NO_ANSWER]
        return {"total": len(mine), "done": len(answered), "open": len(mine) - len(answered)}

    async def _deliver_screen(self, session: Session, user_id: int, screen) -> None:
        keyboard = _kb(screen.keyboard)
        delivery = self.repo.poll_delivery(session.id, user_id)
        prev_mid = delivery.get("message_id") if delivery else None
        mid = None
        if prev_mid:
            try:
                await self.api.edit_message_text(user_id, prev_mid, screen.text, keyboard)
                mid = prev_mid
            except Exception as exc:
                if _is_not_modified(exc):
                    mid = prev_mid  # экран уже показан — это успех
                else:
                    log.warning(
                        "edit опроса %s не удался (%s): отправляю новым сообщением",
                        prev_mid,
                        exc,
                    )
                    # prev_mid не используется: Telegram не дал редактировать —
                    # доставляем новым сообщением и сохраняем его ID
        if mid is None:
            try:
                msg = await self.api.send_message(user_id, screen.text, keyboard)
                mid = msg["message_id"]
            except Exception as exc:  # TelegramError/сеть: помечаем и повторим позже
                status = "no_dm" if _is_blocked(str(exc)) else "failed"
                self.repo.upsert_poll_delivery(session.id, user_id, status, error=str(exc))
                self.repo.log(
                    "poll_delivery_failed", f"session={session.id} user={user_id} {status}: {exc}"
                )
                return
        self.repo.upsert_poll_delivery(session.id, user_id, "sent", message_id=mid)
        self.repo.set_member_dm_ok(user_id, True)
        # ui_state пишем ТОЛЬКО если он не указывает на другое живое сообщение:
        # /start мог только что перерисовать его в welcome — не затираем выбор
        st = self.repo.get_ui_state(user_id)
        if not st.get("message_id") or st.get("message_id") == mid:
            self.repo.set_ui_state(user_id, user_id, mid, {"s": "main"})

    async def _retry_polls(self, session: Session) -> None:
        for row in self.repo.list_poll_delivery(session.id):
            if row["status"] in ("pending", "failed") and row["attempts"] < 3:
                member = self.repo.get_member(row["user_id"])
                if member is None:
                    continue
                mine = [
                    q
                    for q in self.repo.list_questions(session.id)
                    if q.assignee_id == member.tg_user_id
                    and q.category == Category.TASK
                    and not q.not_task
                ]
                if not mine:
                    continue
                from .ui import screens

                screen = screens.main_screen(
                    member.display_name, self._stats(mine), session_active=True
                )
                await self._deliver_screen(session, member.tg_user_id, screen)

    # ==== напоминание ====
    async def _send_reminder(self, session: Session) -> None:
        from .publisher import enqueue_notice

        # напоминание уже в очереди/доставлено (переживает сбой после отправки)?
        rows = [r for r in self.repo.outbox_by_session(session.id) if r["kind"] == "reminder"]
        if any(r["status"] in ("pending", "sent") for r in rows):
            if (
                any(r["status"] == "sent" for r in rows)
                and not self.repo.get_session(session.id).reminder_sent
            ):
                self.repo.update_session(session.id, reminder_sent=True)
            return
        enqueue_notice(self.repo, session.id, REMINDER_TEXT, kind="reminder")
        ok = await self._deliver_notice(session)
        if ok:
            self.repo.update_session(session.id, reminder_sent=True)
            self.repo.log("reminder_sent", f"session={session.id}")

    async def _deliver_notice(self, session: Session) -> bool:
        from .publisher import deliver_one

        rows = [
            r
            for r in self.repo.outbox_by_session(session.id)
            if r["kind"] in ("notice", "reminder") and r["status"] == "pending"
        ]
        ok = False
        for row in rows:
            if await deliver_one(
                self.repo,
                self.api,
                row,
                self.settings.target_chat_id,
                self.settings.target_thread_id,
                self.settings.use_rich,
            ):
                ok = True
        return ok

    # ==== дедлайн: снимок, публикация, закрытие ====
    async def _close_and_publish(self, session: Session, now: datetime) -> None:
        from .ingest import select_supplements
        from .publisher import deliver_one, enqueue_final, enqueue_notice
        from .renderer import build_final_document

        session = self.repo.get_session(session.id) or session
        if session.state in (SessionState.CLOSED, SessionState.CLOSED_NO_PROTOCOL):
            return
        candidate = self._protocol_candidate(session)
        supplements = select_supplements(self.repo.list_protocol_messages(session.id), candidate)
        questions = self.repo.list_questions(session.id)
        snap = snapshot_questions(questions, session)
        snap["supplements"] = supplements
        if candidate:
            snap["protocol_text"] = (
                candidate["payload"].get("text") or candidate["payload"].get("doc_text") or ""
            )
            snap["protocol_chat_id"] = candidate["chat_id"]
            snap["protocol_message_id"] = candidate["message_id"]
        created = self.repo.save_snapshot(session.id, snap, now)  # один раз (уникальность)
        if not created:
            # снимок уже зафиксирован ранее (сбой после 21:30, повтор закрытия):
            # публикуем ИМЕННО снимок, живые изменения после дедлайна не попадают
            saved = self.repo.get_snapshot(session.id)
            if saved is not None:
                snap = saved
        self.repo.update_session(session.id, snapshot_taken=True)

        if candidate is None and not questions:
            enqueue_notice(self.repo, session.id, NO_PROTOCOL_TEXT, kind="notice")
            await self._deliver_notice(session)
            self.repo.update_session(
                session.id, state=SessionState.CLOSED_NO_PROTOCOL, closed_at=now
            )
            self.repo.log("closed_no_protocol", f"session={session.id}")
            return

        doc = build_final_document(snap)
        enqueue_final(self.repo, session.id, doc)
        delivered = False
        for row in self.repo.outbox_by_session(session.id):
            if row["kind"] != "final_protocol" or row["status"] != "pending":
                continue
            if await deliver_one(
                self.repo,
                self.api,
                row,
                self.settings.target_chat_id,
                self.settings.target_thread_id,
                self.settings.use_rich,
            ):
                delivered = True
        if delivered:
            self.repo.update_session(session.id, published_at=now)
        self.repo.update_session(session.id, state=SessionState.CLOSED, closed_at=now)
        self.repo.log(
            "closed", f"session={session.id} snapshot_created={created} delivered={delivered}"
        )

    async def _flush_outbox(self) -> None:
        from .publisher import deliver_pending

        await deliver_pending(
            self.repo,
            self.api,
            self.settings.target_chat_id or 0,
            self.settings.target_thread_id,
            self.settings.use_rich,
        )

    # ==== очистка завершённых сессий (в начале нового цикла) ====
    def purge_finished_sessions(self, keep_session_id: int) -> int:
        """Удаляет содержимое закрытых сессий (все доставки подтверждены). Возвращает число."""
        purged = 0
        for s_row in self.repo.conn.execute(
            "SELECT id FROM sessions WHERE id != ? AND is_test=0 AND state IN ('closed','closed_no_protocol')",
            (keep_session_id,),
        ).fetchall():
            sid = s_row["id"]
            rows = self.repo.outbox_by_session(sid)
            if any(r["status"] == "pending" for r in rows):
                continue  # ждём подтверждённой доставки
            with self.repo.tx() as c:
                c.execute("DELETE FROM questions WHERE session_id=?", (sid,))
                c.execute("DELETE FROM protocol_messages WHERE session_id=?", (sid,))
                c.execute("DELETE FROM poll_delivery WHERE session_id=?", (sid,))
                c.execute("DELETE FROM snapshots WHERE session_id=?", (sid,))
                c.execute("DELETE FROM outbox WHERE session_id=?", (sid,))
                c.execute("DELETE FROM sessions WHERE id=?", (sid,))
            purged += 1
        return purged

    # ==== ручной тестовый режим (отдельный чат, команды /test_start /test_finish) ====
    async def test_ensure_session(self, now: datetime) -> Session:
        """Активная тестовая сессия; создаётся по команде /test_start.

        Тестовая сессия (is_test=1) невидима обычному циклу (_close_stale,
        active_regular_session); controller.active_session её видит — кнопки
        работают в тестовой сессии так же, как в обычной. cycle_end = now+24ч:
        окно ручного тестирования, до него контроллер принимает ответы.
        """
        s = self.repo.test_session()
        if s is not None:
            return s
        start = self.clock.now()
        end = start + timedelta(hours=24)
        s = self.repo.create_session(
            start, end, SessionState.AWAITING_PROTOCOL, start, is_test=True
        )
        self.repo.log("test_session_created", f"session={s.id}")
        return s

    async def test_start(self, initiator_id: int, now: datetime) -> str:
        """/test_start: анализ последнего тестового протокола + рассылка опросов.

        LLM — тот же, что настроен (реальный RouterAI при real/auto+ключ);
        при отказе реального LLM включается явный mock_fallback, как в обычном
        режиме. Повтор команды ничего не меняет (анализ уже выполнен).
        Возвращает текст для ответа инициатору.
        """
        session = await self.test_ensure_session(now)
        session = self.repo.get_session(session.id) or session
        candidate = self._protocol_candidate(session)
        if candidate is None:
            return (
                "Тестовый протокол не найден. Пришлите текст протокола "
                "в тестовый топик и повторите /test_start."
            )
        if session.analysis_done:
            questions = self.repo.list_questions(session.id)
            return (
                f"Тестовая сессия #{session.id} уже проанализирована: "
                f"вопросов {len(questions)}, опросы разосланы. Завершите: /test_finish"
            )
        result = await self.run_analysis(session, now)
        created = result.get("created", 0)
        return (
            f"Тест-анализ выполнен: вопросов {created}, модель {result.get('model', '?')}. "
            "Опросы отправлены зарегистрированным участникам. Завершение: /test_finish"
        )

    async def test_finish(self, initiator_id: int, now: datetime) -> str:
        """/test_finish: снимок статусов + публикация в тестовый топик + закрытие.

        Повторный вызов не публикует второй раз (enqueue_final идемпотентен,
        закрытая сессия не обрабатывается).
        """
        session = self.repo.test_session()
        if session is None:
            return "Нет активной тестовой сессии. Начните с /test_start."
        session = self.repo.get_session(session.id) or session
        if session.state in (SessionState.CLOSED, SessionState.CLOSED_NO_PROTOCOL):
            return "Тестовая сессия уже завершена."
        if not session.analysis_done:
            return "Сначала /test_start — анализ протокола и рассылка опросов."

        from .ingest import select_supplements
        from .publisher import deliver_one, enqueue_final
        from .renderer import build_final_document

        candidate = self._protocol_candidate(session)
        supplements = select_supplements(self.repo.list_protocol_messages(session.id), candidate)
        questions = self.repo.list_questions(session.id)
        snap = snapshot_questions(questions, session)
        snap["supplements"] = supplements
        if candidate:
            snap["protocol_text"] = (
                candidate["payload"].get("text") or candidate["payload"].get("doc_text") or ""
            )
            snap["protocol_chat_id"] = candidate["chat_id"]
            snap["protocol_message_id"] = candidate["message_id"]
        created = self.repo.save_snapshot(session.id, snap, now)
        if not created:
            saved = self.repo.get_snapshot(session.id)
            if saved is not None:
                snap = saved
        self.repo.update_session(session.id, snapshot_taken=True)

        doc = build_final_document(snap)
        chat_id = self.settings.test_chat_id
        thread_id = self.settings.test_thread_id
        enqueue_final(self.repo, session.id, doc)
        delivered = False
        for row in self.repo.outbox_by_session(session.id):
            if row["kind"] != "final_protocol" or row["status"] != "pending":
                continue
            # доставляем в тестовый чат: координаты в payload переопределяют основные
            row = {**row, "payload": {**row["payload"], "chat_id": chat_id, "thread_id": thread_id}}
            if await deliver_one(
                self.repo, self.api, row, chat_id, thread_id, self.settings.use_rich
            ):
                delivered = True
        if delivered:
            self.repo.update_session(session.id, published_at=now)
        self.repo.update_session(session.id, state=SessionState.CLOSED, closed_at=now)
        self.repo.log(
            "test_closed",
            f"session={session.id} snapshot_created={created} delivered={delivered}",
        )
        if not delivered:
            return "Документ поставлен в очередь, но доставка в тестовый топик не удалась — повторю при следующем тике."
        return "Тест-публикация выполнена: итоговый протокол отправлен в тестовый топик."


def _is_blocked(err: str) -> bool:
    return "blocked" in err.lower() or "403" in err or "bot was blocked" in err.lower()


def _is_not_modified(exc: Exception) -> bool:
    """Telegram «message is not modified» — экран уже показывает этот текст."""
    s = str(exc).lower()
    return "not modified" in s


def _kb(keyboard) -> dict | None:
    if not keyboard:
        return None
    return {
        "inline_keyboard": [
            [{"text": btn.label, "callback_data": btn.data} for btn in row] for row in keyboard
        ]
    }
