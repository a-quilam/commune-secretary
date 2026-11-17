"""Машина недельного цикла. Все переходы идемпотентны и восстанавливаются после перезапуска.

Границы (MSK): старт цикла вт 22:00 -> напоминание ср 06:00 -> анализ вт 12:00 ->
опросы и ответы до вт 21:30 -> снимок и публикация в 21:30 -> закрытие сессии.
"""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import datetime, timedelta

from .clock import CycleBounds, compute_cycle
from .config import Settings
from .domain import (
    Category,
    MembershipState,
    Question,
    Screen,
    Session,
    SessionState,
    SourceMessage,
    Status,
)
from .llm.base import LLMClient, LLMError, members_to_refs
from .storage import Repo, iso, snapshot_questions

log = logging.getLogger("secretary.scheduler")

# Состояния ui_state.screen.s, означающие незавершённый ВВОД пользователя
# (текстовое поле открыто). Доставка опроса в эти состояния откладывается
# (§22), чтобы не затереть ввод. Зеркало _INPUT_STATES контроллера
# (ui/controller.py — файл UX-инженера; здесь свой кортеж, чтобы не
# создавать импорт scheduler -> ui.controller).
INPUT_STATES = ("cm", "cmst", "wusr", "name", "enme", "add_member")

REMINDER_TEXT = "Пришлите протокол собрания в чат"
NO_PROTOCOL_TEXT = (
    "Протокол собрания не поступил — вопросов нет, ничего не рассылаю. "
    "Присылайте протокол после следующего собрания, сессия начнётся заново."
)
# Окно анализа (вт 12:00 МСК + ANALYSIS_WINDOW_MIN) задаётся в clock.compute_cycle.
# Ровно ОДНА попытка анализа на недельную сессию: отметка о потраченной
# попытке пишется в SQLite ДО сетевого вызова (см. run_analysis) и после
# сбоя/тайм-аута/SIGKILL/перезапуска модель автоматически не вызывается снова.
ANALYSIS_FAILED_TEXT = (
    "⚠️ Протокол получен, но анализ не завершён: вопросы не созданы, личные "
    "опросы не рассылались. Исходный протокол сохранён без изменений. Повтор "
    "возможен после нового/исправленного протокола или вручную; при постоянном "
    "сбое проверьте доступность модели и ключ."
)
ANALYSIS_INCOMPLETE_TEXT = (
    "⚠️ Протокол получен, но анализ не был доведён до конца: набор вопросов "
    "мог остаться неполным, поэтому личных опросов не рассылалось и итоговый "
    "протокол не публикуется. Исходный протокол сохранён без изменений. "
    "Пришлите протокол заново или повторите анализ вручную."
)
# Ручной анализ (ТЗ C5/C7): короткие сообщения в исходном топике.
ANALYSIS_ALREADY_RUNNING_TEXT = "Анализ уже выполняется"
ANALYSIS_STRUCTURE_ERROR_TEXT = "Ответ ИИ получен, но его структура не прошла проверку"
ANALYSIS_NO_PROTOCOL_TEXT = "Протокол не найден: в целевой сессии нет сохранённого текста"
# Ручной протокол (ТЗ D6).
NO_QUESTIONS_TEXT = "Пока нет обработанных вопросов. Сначала запустите /analyze"
# Личное напоминание в день дедлайна (§34): вт 18:00 = дедлайн - 3ч30м.
PERSONAL_REMINDER_BEFORE = timedelta(hours=3, minutes=30)
PERSONAL_REMINDER_TEXT = (
    "⏰ До дедлайна осталось меньше 3,5 часов. У тебя есть неотвеченные вопросы "
    "— открой «Мои вопросы» и ответь, пожалуйста."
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
            await self.flush_outbox()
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
            corpus = self._weekly_corpus(session)
            need_analysis = now >= bounds.analysis_at and not corpus.is_empty
            if need_analysis and not session.analysis_done:
                if (session.llm_mode or "") == "analysis_failed":
                    # Отказ LLM: автоматических повторов НЕТ. Тик только
                    # выставляет явную диагностику в целевой топик (outbox);
                    # модель автоматически больше не вызывается — ни на
                    # следующих тиках, ни после перезапуска. Повтор возможен
                    # лишь по явному событию (новый/исправленный протокол) или
                    # вручную (/test_start).
                    await self._notify_analysis_failed(session)
                    return
                if bounds.analysis_window_end <= now:
                    # Окно анализа (вт 12:00 + ANALYSIS_WINDOW) прошло, а
                    # попытки не было (например, бот поднялся позже): догонять
                    # и вызывать модель в другие часы ЗАПРЕЩЕНО. Явная
                    # диагностика; корпус остаётся в БД.
                    await self._notify_analysis_failed(session)
                    return
                await self.run_analysis(session, now)
                return
            if (
                not need_analysis
                and now >= bounds.reminder_at
                and not session.reminder_sent
                and not self._protocol_heading_in_window(session, bounds)
            ):
                await self._send_reminder(session)
        elif session.state == SessionState.COLLECTING:
            await self._retry_polls(session)
            await self._retry_whois_delivery(session)
            await self._send_personal_reminder(session, now, bounds)

    async def _notify_analysis_failed(
        self, session: Session, text: str = ANALYSIS_FAILED_TEXT, kind: str = "analysis_failed"
    ) -> None:
        """Явная диагностика отказа/незавершённости анализа (существующая
        инфраструктура уведомлений: outbox -> целевой топик). Постановка
        идемпотентна: флаг в meta + дедуп по тексту в enqueue_notice; доставка
        повторяется, пока не подтверждена."""
        from .publisher import enqueue_notice

        key = f"analysis_failed_notified:{session.id}:{kind}"
        if (self.repo.meta_get(key) or "") != "1":
            enqueue_notice(self.repo, session.id, text, kind="notice")
            self.repo.meta_set(key, "1")
            self.repo.log("analysis_failed_notified", f"session={session.id} kind={kind}")
        await self._deliver_notice(session)

    async def _notify_unverified(self, session: Session, unverified_rows: list[dict]) -> None:
        """Уведомление суперадмина о неподтверждённых пунктах (ТЗ A6).

        Частичный результат означает, что часть пунктов изолирована: они НЕ
        назначены, НЕ опрошены и НЕ опубликованы как факты — но не должны
        исчезнуть без следа. Уведомление идёт в целевой топик существующей
        инфраструктурой (outbox/notice) и ставится один раз на КАЖДЫЙ
        изменившийся набор проблем (повторный анализ с тем же набором
        дубликата не создаёт).
        """
        import hashlib

        from .publisher import enqueue_notice

        n = len(unverified_rows)
        reasons = "; ".join(
            f"#{i}: {r.get('reason') or 'цитата не подтверждена'}"
            for i, r in enumerate(unverified_rows, start=1)
        )
        digest = hashlib.sha256(reasons.encode("utf-8")).hexdigest()[:12]
        key = f"analysis_unverified_notified:{session.id}"
        if (self.repo.meta_get(key) or "") == digest:
            await self._deliver_notice(session)
            return
        text = (
            "⚠️ Анализ выполнен частично. Не подтверждённые пункты не опубликованы "
            "как факты: не назначены и не разосланы в личные опросы.\n"
            f"Неподтверждённых пунктов: {n}.\n"
            f"Причины: {reasons}\n"
            "Пункты сохранены в реестре для ручной проверки."
        )
        enqueue_notice(self.repo, session.id, text, kind="notice")
        self.repo.meta_set(key, digest)
        self.repo.log(
            "analysis_unverified_notified", f"session={session.id} count={n}"
        )
        await self._deliver_notice(session)

    # ==== личное напоминание (D06, §34) ====
    def _personal_reminder_flag(self, session_id: int) -> bool:
        """Флаг personal_reminder_sent читается напрямую: колонка добавлена
        миграцией (пакет A), а dataclass Session/Repo.update_session её не
        знают (storage.py вне зоны пакета D)."""
        row = self.repo.conn.execute(
            "SELECT personal_reminder_sent FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        return bool(row and row["personal_reminder_sent"])

    def _set_personal_reminder_flag(self, session_id: int, value: bool = True) -> None:
        # идемпотентно: пишем флаг одной константой; вне Repo.update_session,
        # потому что тот допускает только фиксированный набор полей
        self.repo.conn.execute(
            "UPDATE sessions SET personal_reminder_sent=? WHERE id=?",
            (1 if value else 0, session_id),
        )
        self.repo.conn.commit()

    async def _send_personal_reminder(
        self, session: Session, now: datetime, bounds: CycleBounds
    ) -> None:
        """Однократное личное напоминание в 18:00 MSK дня дедлайна (§34).

        Флаг ставится ДО отправки: сбой доставки не приведёт к повтору на
        каждый тик (идемпотентность важнее гарантии доставки). Отправка —
        каждому ACTIVE с неотвеченными вопросами, без клавиатуры: напоминание
        не разрушает актуальный экран и не создаёт вторую клавиатуру.
        """
        deadline_18 = bounds.deadline - PERSONAL_REMINDER_BEFORE  # вт 18:00 MSK
        if now < deadline_18:
            return
        if self._personal_reminder_flag(session.id):
            return  # уже отправлялось (после перезапуска повтор запрещён)
        self._set_personal_reminder_flag(session.id, True)  # флаг ДО отправки (§34)
        for member in self.repo.list_active_members():
            mine = self._my_tasks(session.id, member.tg_user_id)
            if not any(q.status == Status.NO_ANSWER for q in mine):
                continue  # все отвечены / вопросов нет — не отправляем (§34)
            try:
                await self.api.send_message(member.tg_user_id, PERSONAL_REMINDER_TEXT)
                self.repo.set_member_dm_ok(member.tg_user_id, True)
            except Exception as exc:
                # чат недоступен: не утверждаем, что доставлено (§34)
                self.repo.log(
                    "personal_reminder_failed",
                    f"session={session.id} user={member.tg_user_id} {exc}",
                )
        self.repo.log("personal_reminder_sent", f"session={session.id}")

    async def _retry_whois_delivery(self, session: Session) -> None:
        """Дополучить whois-экраны, не отправленные при анализе (сбой лички).

        Повтор тика не создаёт вторую активную клавиатуру (§22): занятым
        собственным опросом экран не отправляется (§22.1), а получателю,
        которому контроллер уже показал whois-экран (message_id записан в
        recipient-строку), повтор не доставляется вовсе.
        """
        questions = self.repo.list_questions(session.id)
        busy: set[int] = set()
        for member in self.repo.list_active_members():
            mine = [
                q
                for q in questions
                if q.assignee_id == member.tg_user_id
                and q.category == Category.TASK
                and not q.not_task
                and q.status == Status.NO_ANSWER
            ]
            if mine:
                busy.add(member.tg_user_id)  # свой опрос важнее whois-очереди (§22.1)
        for req in self.repo.list_name_requests(session.id):
            if req.state.value != "open":
                continue
            undelivered = [
                r["user_id"]
                for r in self.repo.list_recipients(req.id)
                if r["state"] == "waiting" and not r["message_id"] and r["user_id"] not in busy
            ]
            if undelivered:
                await self._deliver_whois(session, req.id, self.clock.now(), skip=busy)

    # ==== протокол ====
    # ==== недельный корпус ====
    def _weekly_corpus(self, session: Session):
        """Построить недельный корпус из ВСЕХ сообщений людей сессии.

        Никакого выбора «главного» протокола: корпус — это все сохранённые
        сообщения людей целевого топика за недельное окно, хронологически.
        message_id/protocol_message_id здесь не участвуют — анализ идёт по
        всему корпусу (см. run_analysis).
        """
        from .ingest import build_corpus

        return build_corpus(
            self.repo.list_chronological_messages(session.id),
            window_start=session.cycle_start,
            window_end=session.cycle_end,
        )

    def _publication_corpus(self, session: Session):
        """Корпус для СНИМКА/публикации: проанализированный текст + поздние сообщения.

        Инвариант: документ строится по тому же тексту, по которому расставлены
        статусы вопросов (якоря block:<i> — индексы блоков этого текста).
        Поэтому зафиксированный при анализе корпус берётся как есть (правка
        старого сообщения нумерацию не сдвигает), а появившиеся ПОСЛЕ анализа
        сообщения дописываются в конец (не теряются, приходят в примечания).
        Если анализ не выполнялся — используется обычный недельный корпус.
        """
        from .ingest import append_late_messages, corpus_from_snapshot

        raw = json.loads(self.repo.meta_get(f"corpus_snapshot:{session.id}") or "null")
        stored = self.repo.list_chronological_messages(session.id)
        if not isinstance(raw, dict):
            from .ingest import build_corpus

            return build_corpus(
                stored, window_start=session.cycle_start, window_end=session.cycle_end
            )
        # append_late_messages отбирает только то, чего нет в зафиксированном
        # корпусе (по message_id), поэтому повторный вызов безопасен
        return append_late_messages(corpus_from_snapshot(raw), stored)

    def _poll_delivery_snapshot(self, session_id: int) -> list[dict]:
        """Данные доставки опросов для сводки: кто получил опрос, кто нет.

        Нужны, чтобы в «нет ответа» не обвинять человека в молчании, когда
        вопрос ему не отправлялся (тестовый режим, отсутствие регистрации,
        сбой доставки). display_name берётся из members, если известен.
        """
        out: list[dict] = []
        for row in self.repo.list_poll_delivery(session_id):
            uid = row.get("user_id")
            member = self.repo.get_member(uid) if uid is not None else None
            out.append(
                {
                    "user_id": uid,
                    "status": row.get("status"),
                    "attempts": row.get("attempts"),
                    "message_id": row.get("message_id"),
                    "display_name": member.display_name if member else None,
                }
            )
        return out

    def _protocol_heading_in_window(self, session: Session, bounds: CycleBounds) -> bool:
        """Есть ли в окне вт 22:00 — ср 06:00 сообщение, начинающееся с шапки.

        Проверка ПРИСУТСТВИЯ протокола (для решения о напоминании), а не выбор
        документа: сообщение с «СОБРАНИЕ дд.мм.гг(гг)» в первой строке.
        """
        from .ingest import has_protocol_heading_in_window

        return has_protocol_heading_in_window(
            self.repo.list_chronological_messages(session.id),
            bounds.start,
            bounds.reminder_at,
        )

    async def on_protocol_saved(self, session: Session, msg: SourceMessage) -> None:
        """СОХРАНЕНО ДЛЯ СОВМЕСТИМОСТИ: немедленного анализа по сообщению НЕТ.

        Каждое входящее сообщение лишь сохраняется в корпус (см. App._handle_message).
        Анализ выполняется ОДИН раз по таймеру (вт 12:00) над всем недельным
        корпусом — поэтому здесь ничего не делается. Метод оставлен как no-op,
        чтобы не ломать вызывающий код/тесты, ожидающие наличие хука.
        """
        return

    # ==== анализ недельного корпуса ====
    async def run_analysis(
        self,
        session: Session,
        now: datetime,
        manual: bool = False,
        *,
        trigger_update_id: int | None = None,
        run_kind: str | None = None,
    ) -> dict:
        """Разбор ВСЕГО недельного корпуса -> вопросы -> личные опросы.

        Поведение (ТЗ A1, A4–A7, C4–C6):
        - один автоматический вызов на сессию (в окне вт 12:00–12:05); ручной
          запуск — явное действие суперадминистратора (`run_kind="manual"`);
        - ответ модели сохраняется в `analysis_runs` СРАЗУ после получения, ДО
          валидации: при сбое разбора он остаётся доступен для локальной
          перепроверки без сети;
        - цитата проверяется детерминированно (analysis.verify_items), и ошибка
          ОТДЕЛЬНОЙ цитаты не уничтожает остальные достоверные вопросы:
          подтверждённые становятся вопросами, неподтверждённые уходят в
          отдельный реестр (unverified_items) с причиной и уведомлением
          суперадминистратору;
        - повторный (ручной) анализ той же сессии НЕ обнуляет прежние ответы:
          совпавшие по якорю вопросы сохраняются (Repo.merge_analysis), новые
          добавляются, опросы повторно не рассылаются.

        Возвращает словарь: created/kept/state/unverified/model/unverified_reasons/
        skipped. При отказе (LLMError) исключение пробрасывается: успех НЕ
        фиксируется, корпус сохранён.
        """
        from .analysis import (
            RUN_FAILED,
            canonical_corpus_hash,
            verify_items,
        )
        from .quotecheck import corpus_index

        session = self.repo.get_session(session.id) or session
        trigger_kind = run_kind or ("manual" if manual else "automatic")
        if session.analysis_done and not manual:
            # Один автоматический анализ на сессию: повторные автотики
            # возвращаются немедленно (ТЗ A1/A7).
            return {"created": 0, "kept": 0, "skipped": "already_done"}
        # ПОВТОРНЫЙ анализ (ТЗ C6) — только по явной команде поверх УСПЕШНО
        # завершённого анализа: прежние вопросы сохраняются. Незавершённый набор
        # (краш между вставкой и сменой состояния) заменяется целиком
        # (commit_analysis), а не «доклеивается» к мусору.
        reanalysis = bool(session.analysis_done) and self._has_existing_questions(session.id)
        # Диагностику отказа пишем, когда у сессии ещё НЕТ успешного анализа:
        # ручной повтор поверх успеха не должен подменять llm_mode на «отказ».
        mark_failure = not reanalysis
        corpus = self._weekly_corpus(session)
        if corpus.is_empty:
            return {"created": 0, "kept": 0, "skipped": "no_corpus"}
        text = corpus.source_text
        if not text.strip():
            return {"created": 0, "kept": 0, "skipped": "empty"}
        if not manual and not reanalysis and self._analysis_attempt_spent(session.id):
            # Автоматическая попытка уже была потрачена (в т.ч. процесс убит
            # после отправки запроса): второй раз модель НЕ вызываем.
            self.repo.log("analysis_attempt_suppressed", f"session={session.id}")
            return {"created": 0, "kept": 0, "skipped": "attempt_spent"}

        corpus_hash = canonical_corpus_hash(corpus)
        # D02/D05: закрытый список — refs для LLM и матчинг строятся только
        # по ACTIVE-участникам (PENDING/ARCHIVED и синтетические id исключены).
        members = self.repo.list_active_members()
        refs = members_to_refs(members)
        llm_mode = self.llm.mode
        # АТОМАРНАЯ отметка ДО сетевого вызова (ТЗ A7): повторная доставка того
        # же события не создаёт вторую попытку, а сбой/тайм-аут/SIGKILL не
        # приводят к автоматическому повторному вызову модели.
        run_id = self.repo.start_analysis_run(
            session.id,
            trigger_kind,
            trigger_update_id=trigger_update_id,
            corpus_hash=corpus_hash,
            model=self.llm.model_name,
            at=now,
        )
        if not manual:
            self._mark_analysis_attempt(session.id, now)
        raw_response: str | None = None
        try:
            result = await self.llm.analyze_protocol(corpus.llm_text, refs)
            raw_response = getattr(result, "raw_response", None)
            if raw_response:
                # Сырой ответ СОХРАНЯЕТСЯ ДО валидации (ТЗ A5): оплаченный
                # результат не теряется при сбое разбора.
                self.repo.save_analysis_raw(run_id, raw_response)
            outcome = verify_items(result, corpus_index(corpus))
        except LLMError as exc:
            raw_response = getattr(exc, "raw_response", None) or raw_response
            self.repo.finish_analysis_run(
                run_id,
                state=RUN_FAILED,
                raw_response=raw_response,
                validation_report=str(exc),
                error_code="llm_error",
                at=now,
            )
            if mark_failure:
                self._mark_analysis_failed(session, exc, now)
            raise
        except Exception as exc:  # сеть/неожиданный сбой: попытка фиксируется как failed
            self.repo.finish_analysis_run(
                run_id,
                state=RUN_FAILED,
                raw_response=raw_response,
                validation_report=repr(exc),
                error_code="unexpected",
                at=now,
            )
            if mark_failure:
                self._mark_analysis_failed(session, LLMError(str(exc)), now)
            raise

        return await self._commit_result(
            session=session,
            now=now,
            corpus=corpus,
            text=text,
            result=result,
            outcome=outcome,
            raw_response=raw_response,
            llm_mode=llm_mode,
            run_id=run_id,
            members=members,
            manual=manual,
            reanalysis=reanalysis,
            mark_failure=mark_failure,
        )

    # ==== ручной анализ (ТЗ C1–C7) ====
    async def manual_analysis(
        self,
        now: datetime,
        *,
        trigger_update_id: int,
        session_id: int | None = None,
    ) -> dict:
        """`/analyze` | `/анализ` — ручной разбор, инициированный суперадмином.

        Возвращает словарь результата для короткого уведомления (ТЗ C7):
        {"outcome": "ok"|"already"|"running"|"no_corpus"|"failed",
         "created":.., "kept":.., "questions":.., "tasks":.., "decisions":..,
         "discussions":.., "polls":.., "unverified":.., "state":.., "session_id":..,
         "reason":..}

        Гарантии (ТЗ C4–C5, A7, E2):
        - в один момент времени для сессии выполняется не более одного анализа
          (SQLite-флаг analysis_running:<sid>); повтор -> «Анализ уже выполняется»
          БЕЗ обращения к API;
        - повторная доставка ТОГО ЖЕ Telegram update не создаёт вторую попытку:
          прогон дедуплицируется по (trigger_update_id, trigger_kind='manual');
        - тот же неизменный корпус уже успешно обработан -> ИИ НЕ вызывается;
        - сохранённый сырой ответ прежнего неудачного анализа сначала
          перепроверяется ЛОКАЛЬНО (без сети); только при неудаче — одна новая
          сетевая попытка;
        - `session_id` (форма `/analyze <id>`) — адресное восстановление:
          только существующая сессия с корпусом; закрытая сессия НЕ открывается
          заново (результат помечается корректирующим);
        - без `session_id` при пустой текущей сессии восстанавливается только
          что закрытая неудачная сессия (≤ 7 суток).
        """
        from .analysis import RUN_COMPLETE, canonical_corpus_hash

        target = self._resolve_manual_session(now, session_id)
        if target is None:
            return {"outcome": "no_corpus", "session_id": session_id}
        session = target
        sid = session.id
        if self.test_analysis_running(sid):
            # Конкурентный запуск: ответ без обращения к API (ТЗ C5).
            return {"outcome": "running", "session_id": sid}
        corpus = self._weekly_corpus(session)
        if corpus.is_empty or not corpus.source_text.strip():
            return {"outcome": "no_corpus", "session_id": sid}
        text = corpus.source_text
        corpus_hash = canonical_corpus_hash(corpus)
        manual_kind = "manual"
        # Повторная доставка того же update не создаёт второй прогон (ТЗ A7/C5):
        # запись привязана к уникальному событию команды.
        prior = self.repo.analysis_run_for_update(trigger_update_id, manual_kind)
        if prior is not None:
            return self._manual_result_from_run(session, prior, outcome="already")
        # Тот же канонический корпус уже успешно обработан -> ИИ не вызываем
        # (ТЗ C4.5): сообщаем об имеющемся результате.
        processed = self.repo.has_processed_corpus(sid, corpus_hash)
        if processed is not None:
            return self._manual_result_from_run(session, processed, outcome="already")

        self._set_analysis_running(sid, True)
        try:
            members = self.repo.list_active_members()
            # C4.6: сохранённый сырой ответ неудачного анализа перепроверяется
            # ЛОКАЛЬНО (сеть не используется) — если он проходит актуальный
            # валидатор, новая оплаченная попытка не нужна.
            recovered = await self._try_local_recovery(
                session, now, corpus, text, members, trigger_update_id
            )
            if recovered is not None:
                return recovered
            result = await self.run_analysis(
                session,
                now,
                manual=True,
                trigger_update_id=trigger_update_id,
                run_kind=manual_kind,
            )
        except LLMError as exc:
            return {
                "outcome": "failed",
                "session_id": sid,
                "reason": _short_reason(exc),
            }
        finally:
            self._set_analysis_running(sid, False)
        if result.get("skipped") in ("no_corpus", "empty"):
            return {"outcome": "no_corpus", "session_id": sid}
        state = result.get("state")
        outcome = "ok" if state in (RUN_COMPLETE, "partial") else "failed"
        payload = self._manual_totals(session, result)
        payload.update({"outcome": outcome, "session_id": sid})
        if outcome == "failed":
            payload["reason"] = ANALYSIS_STRUCTURE_ERROR_TEXT
        return payload

    def _resolve_manual_session(self, now: datetime, session_id: int | None) -> Session | None:
        """Сессия для ручного анализа (ТЗ C3): явная либо текущая/предыдущая."""
        if session_id is not None:
            s = self.repo.get_session(int(session_id))
            if s is None or s.is_test:
                return None
            corpus = self._weekly_corpus(s)
            if corpus.is_empty:
                return None  # адресное восстановление: только сессия С КОРПУСОМ
            return s
        current = self.repo.active_regular_session()
        if current is not None:
            corpus = self._weekly_corpus(current)
            if not corpus.is_empty:
                return current
        # текущая сессия пуста: восстановление только что закрытой неудачной
        return self.repo.recently_closed_failed_session(now)

    async def _try_local_recovery(
        self, session, now, corpus, text, members, trigger_update_id: int
    ) -> dict | None:
        """Локальная перепроверка сырого ответа неудачного анализа (ТЗ C4.6).

        Возвращает результат как у обычного прогона либо None, если сохранённого
        ответа нет/он не проходит валидатор (тогда разрешена одна новая сетевая
        попытка). Сеть здесь НЕ используется по построению.
        """
        from .analysis import RUN_FAILED, canonical_corpus_hash, parse_raw_response, verify_items
        from .llm.base import ClassificationResult
        from .quotecheck import corpus_index

        run = self.repo.last_failed_run_with_raw(session.id)
        if run is None or not run.get("raw_response"):
            return None
        try:
            result = parse_raw_response(run["raw_response"], ClassificationResult)
        except LLMError as exc:
            self.repo.log(
                "analysis_local_replay_failed",
                f"session={session.id} run={run['id']} {_short_reason(exc)}",
            )
            return None
        outcome = verify_items(result, corpus_index(corpus))
        if outcome.state == RUN_FAILED:
            # Локально восстановить не удалось: новая явная команда разрешает
            # одну новую сетевую попытку (см. run_analysis).
            self.repo.log(
                "analysis_local_replay_failed",
                f"session={session.id} run={run['id']} no_verified_items",
            )
            return None
        if self.test_analysis_running(session.id):
            self._set_analysis_running(session.id, False)
        # Новая запись прогона привязана к событию команды (ТЗ A7): ручная
        # попытка учитывается отдельно, повтор update её не дублирует.
        new_run = self.repo.start_analysis_run(
            session.id,
            "manual",
            trigger_update_id=trigger_update_id,
            corpus_hash=canonical_corpus_hash(corpus),
            model=self.llm.model_name,
            at=now,
        )
        self.repo.save_analysis_raw(new_run, run["raw_response"])
        self.repo.log(
            "analysis_local_recovered",
            f"session={session.id} run={run['id']} -> {new_run} state={outcome.state}",
        )
        committed = await self._commit_result(
            session=session,
            now=now,
            corpus=corpus,
            text=text,
            result=result,
            outcome=outcome,
            raw_response=run["raw_response"],
            llm_mode=self.llm.mode,
            run_id=new_run,
            members=members,
            manual=True,
            reanalysis=bool(session.analysis_done) and self._has_existing_questions(session.id),
            mark_failure=False,
        )
        payload = self._manual_totals(session, committed)
        payload.update({"outcome": "ok", "session_id": session.id, "recovered": True})
        return payload

    def _manual_result_from_run(self, session: Session, run: dict, *, outcome: str) -> dict:
        """Ответ по уже имеющемуся прогону (без нового вызова ИИ, ТЗ C4.5/C5)."""
        questions = self.repo.list_questions(session.id)
        payload = {
            "outcome": outcome,
            "session_id": session.id,
            "created": 0,
            "kept": len(questions),
            "questions": len(questions),
            "tasks": sum(1 for q in questions if q.category == Category.TASK),
            "decisions": sum(1 for q in questions if q.category == Category.DECISION),
            "discussions": sum(1 for q in questions if q.category == Category.DISCUSSION),
            "polls": 0,
            "unverified": self.repo.count_unverified_items(session.id),
            "state": run.get("state"),
            "run_id": run.get("id"),
        }
        return payload

    def _manual_totals(self, session: Session, result: dict) -> dict:
        """Итоги для короткого уведомления (ТЗ C7): вопросы по категориям + рассылки."""
        questions = self.repo.list_questions(session.id)
        created = int(result.get("created") or 0)
        new_tasks = sum(
            1 for q in questions if q.category == Category.TASK and not q.not_task
        )
        return {
            "created": created,
            "kept": int(result.get("kept") or 0),
            "questions": len(questions),
            "tasks": new_tasks,
            "decisions": sum(1 for q in questions if q.category == Category.DECISION),
            "discussions": sum(1 for q in questions if q.category == Category.DISCUSSION),
            "polls": self._polls_sent_count(session.id),
            "unverified": int(result.get("unverified") or 0),
            "state": result.get("state"),
            "run_id": result.get("run_id"),
        }

    def _polls_sent_count(self, session_id: int) -> int:
        return sum(
            1 for r in self.repo.list_poll_delivery(session_id) if r.get("status") == "sent"
        )

    # ==== ручной протокол (ТЗ D1–D6) ====
    async def manual_protocol(
        self, now: datetime, *, session_id: int | None = None
    ) -> dict:
        """`/protocol` | `/протокол` — опубликовать протокол по снимку на вызов.

        Возвращает {"outcome": "ok"|"no_questions"|"failed", "session_id":..,
        "version":.., "edited":bool, "delivered":bool, "reason":..}.
        Гарантии (ТЗ D1–D6):
        - LLM НЕ вызывается (никакого повторного чтения протокола моделью);
        - состояние сессии НЕ меняется: не закрывается, статусы не сбрасываются,
          публикация вторника 21:30 не отменяется;
        - данные берутся только из выбранной сессии (смешивания корпусов нет);
        - идентичное содержимое не создаёт новое сообщение; изменённое — правка
          собственного сообщения (если Telegram позволяет) либо новая версия с
          ссылкой на прежнюю;
        - для закрытой сессии — корректирующая/дополнительная версия.
        """
        session = self._resolve_report_session(session_id)
        if session is None:
            return {"outcome": "no_questions", "session_id": session_id}
        questions = self.repo.list_questions(session.id)
        if not questions:
            # D6: анализ не выполнялся / не дал вопросов — ИИ автоматически не
            # запускаем, сообщаем прямо.
            state = (self.repo.latest_analysis_run(session.id) or {}).get("state")
            if state == "failed" or (session.llm_mode or "") == "analysis_failed":
                return {
                    "outcome": "failed",
                    "session_id": session.id,
                    "reason": ANALYSIS_STRUCTURE_ERROR_TEXT,
                }
            return {"outcome": "no_questions", "session_id": session.id}

        corrected = session.state in (
            SessionState.CLOSED,
            SessionState.CLOSED_NO_PROTOCOL,
        )
        prev = self.repo.get_protocol_report(session.id)
        # Идентичность содержимого считается по БАЗОВОМУ документу без пометок
        # версии: повтор команды с прежними данными не должен выглядеть как
        # «изменение» только из-за номера версии (ТЗ D5).
        base_doc, content_hash = self._build_report_doc(session, now, corrected=corrected)
        if prev is not None and (prev.get("content_hash") or "") == content_hash:
            # Идентичное содержимое (D5): новое сообщение НЕ создаём.
            return await self._deliver_report(
                session, base_doc, content_hash, int(prev.get("version") or 1),
                prev, None, now, corrected,
            )
        version = int(prev.get("version") or 0) + 1 if prev else 1
        prev_mid = int(prev["message_id"]) if prev and prev.get("message_id") else None
        # D5: изменённое содержимое — сначала правка СВОЕГО сообщения, если
        # Telegram допускает; иначе новая версия с явным номером и ссылкой.
        if (
            prev_mid is not None
            and not base_doc.is_long
            and await self._try_edit_report(session, prev_mid, content_hash, base_doc, prev, now, version)
        ):
            return {
                "outcome": "ok",
                "session_id": session.id,
                "version": version,
                "edited": True,
                "delivered": True,
                "corrective": corrected,
            }
        doc = self._report_versioned_doc(
            session, now, version=version, prev_mid=prev_mid, corrected=corrected
        )
        return await self._deliver_report(
            session, doc, content_hash, version, prev, prev_mid, now, corrected
        )

    def _resolve_report_session(self, session_id: int | None) -> Session | None:
        """Сессия для ручного протокола (ТЗ D2): явная, текущая либо последняя с вопросами."""
        if session_id is not None:
            s = self.repo.get_session(int(session_id))
            if s is None or s.is_test:
                return None
            return s
        current = self.repo.active_regular_session()
        if current is not None and self.repo.list_questions(current.id):
            return current
        # текущая пуста/закрыта: последняя сессия с подтверждёнными вопросами —
        # корректирующая публикация закрытой сессии, БЕЗ её повторного открытия.
        return self.repo.latest_regular_session_with_questions()

    def _report_snapshot(self, session: Session, now: datetime, questions) -> dict:
        """Снимок РУЧНОГО протокола на момент вызова (ТЗ D5).

        Никаких мутаций БД: только чтение вопросов/доставки/реестра
        неподтверждённых и анализ-состояния. Исходный текст протокола в
        документ не включается (C7/D4).
        """
        from .storage import snapshot_questions

        snap = snapshot_questions(questions, session, now)
        snap["poll_delivery"] = self._poll_delivery_snapshot(session.id)
        snap["test_only"] = bool(session.is_test and self.settings.test_only)
        snap["unverified_items"] = self.repo.list_unverified_items(session.id)
        snap["analysis_state"] = self._report_analysis_state(session)
        return snap

    def _report_analysis_state(self, session: Session) -> str:
        """Состояние анализа для явной пометки неполноты (ТЗ D4).

        complete | partial | failed | absent — берётся из последнего прогона,
        при отсутствии прогонов — по флагу analysis_done сессии.
        """
        run = self.repo.latest_analysis_run(session.id)
        if run is not None:
            state = run.get("state")
            if state in ("complete", "partial", "failed"):
                return state
        if session.analysis_done:
            # Прогон завершился без частичных: неподтверждённых нет.
            return "partial" if self.repo.list_unverified_items(session.id) else "complete"
        return "absent"

    def _build_report_doc(
        self, session: Session, now: datetime, *, corrected: bool
    ) -> tuple[object, str]:
        """БАЗОВЫЙ документ ручного протокола и его хеш (D4/D5).

        Пометки версии/корректировки в базовый документ НЕ входят: хеш
        идентичности считается по нему, иначе повтор команды с прежними данными
        выглядел бы как «изменение» только из-за номера версии.
        """
        from .renderer import build_protocol_report

        questions = self.repo.list_questions(session.id)
        snap = self._report_snapshot(session, now, questions)
        if corrected:
            snap["report_is_corrective"] = True
        doc = build_protocol_report(snap)
        return doc, _report_content_hash(doc.text)

    def _report_versioned_doc(
        self,
        session: Session,
        now: datetime,
        *,
        version: int,
        prev_mid: int | None,
        corrected: bool,
    ):
        """Документ новой ВЕРСИИ: явный номер и ссылка на прежнее сообщение (D5)."""
        from .renderer import build_protocol_report

        questions = self.repo.list_questions(session.id)
        snap = self._report_snapshot(session, now, questions)
        snap["report_version"] = version
        snap["report_prev_message_id"] = prev_mid
        if corrected:
            snap["report_is_corrective"] = True
        return build_protocol_report(snap)

    async def _try_edit_report(
        self,
        session: Session,
        message_id: int,
        content_hash: str,
        doc,
        prev: dict,
        now: datetime,
        version: int,
    ) -> bool:
        """Правка собственного сообщения протокола (ТЗ D5). False — публикуем версию."""
        from .tg.api import TelegramError

        try:
            await self.api.edit_message_text(
                self.settings.target_chat_id, message_id, doc.text
            )
        except TelegramError as exc:
            log.info("правка ручного протокола (mid=%s) не удалась: %s", message_id, exc)
            return False
        except Exception:
            log.exception("правка ручного протокола не удалась: публикую новую версию")
            return False
        self.repo.save_protocol_report(
            session.id,
            content_hash=content_hash,
            document=doc.text,
            chat_id=self.settings.target_chat_id,
            message_id=message_id,
            prev_message_id=int(prev["message_id"]) if prev and prev.get("message_id") else None,
            at=now,
            version=version,
        )
        self.repo.log(
            "manual_protocol_edited", f"session={session.id} version={version} mid={message_id}"
        )
        return True

    async def _deliver_report(
        self,
        session: Session,
        doc,
        content_hash: str,
        version: int,
        prev: dict | None,
        prev_message_id: int | None,
        now: datetime,
        corrected: bool,
    ) -> dict:
        """Поставить ручной протокол в outbox и доставить (ТЗ D5/E2)."""
        from .publisher import deliver_one, enqueue_report

        outbox_id = enqueue_report(
            self.repo,
            session.id,
            doc,
            content_hash=content_hash,
            version=version,
            prev_message_id=prev_message_id,
            use_rich=self.settings.use_rich,
        )
        delivered = False
        if outbox_id is not None:
            row = next(
                (r for r in self.repo.outbox_by_session(session.id) if r["id"] == outbox_id), None
            )
            if row is not None and row["status"] == "pending":
                delivered = await deliver_one(
                    self.repo,
                    self.api,
                    row,
                    self.settings.target_chat_id,
                    self.settings.target_thread_id,
                    self.settings.use_rich,
                )
        self.repo.save_protocol_report(
            session.id,
            content_hash=content_hash,
            document=doc.text,
            chat_id=self.settings.target_chat_id,
            message_id=self._last_report_message_id(session),
            prev_message_id=prev_message_id,
            at=now,
            version=version,
        )
        self.repo.log(
            "manual_protocol_published",
            f"session={session.id} version={version} delivered={delivered} "
            f"corrective={corrected}",
        )
        return {
            "outcome": "ok",
            "session_id": session.id,
            "version": version,
            "edited": False,
            "delivered": delivered,
            "corrective": corrected,
        }

    def _last_report_message_id(self, session: Session) -> int | None:
        """tg message_id последней доставленной части ручного протокола."""
        rows = [
            r
            for r in self.repo.outbox_by_session(session.id)
            if r["kind"] in ("manual_report", "manual_report_part")
            and r["tg_message_id"] is not None
        ]
        if not rows:
            return None
        return int(rows[-1]["tg_message_id"])

    async def _commit_result(
        self,
        *,
        session: Session,
        now: datetime,
        corpus,
        text: str,
        result,
        outcome,
        raw_response: str | None,
        llm_mode: str,
        run_id: int,
        members,
        manual: bool,
        reanalysis: bool,
        mark_failure: bool,
    ) -> dict:
        """Зафиксировать ПРОВЕРЕННЫЙ результат ответа модели (общий путь).

        Вызывается и сетевым прогоном (run_analysis), и ЛОКАЛЬНОЙ перепроверкой
        сохранённого сырого ответа (manual_analysis, ТЗ C4.6): правила
        частичных результатов (A6), дублей, реестра неподтверждённых пунктов и
        слияния при повторном анализе (C6) не могут разойтись между путями.
        """
        from .analysis import RUN_COMPLETE, RUN_FAILED, RUN_PARTIAL

        state = outcome.state
        unverified_rows = list(_unverified_rows(outcome))
        # Реестр неподтверждённых пунктов (ТЗ A6): сохраняется ВСЕГДА, даже если
        # список пуст — прежние записи не должны «залипать» после нового разбора.
        self.repo.replace_unverified_items(session.id, run_id, unverified_rows)

        if outcome.duplicates:
            # Полный повтор одного и того же пункта (совпали диапазон И подпись
            # item) — отброшен как дубль ответа модели. Это НЕ повод отклонять
            # весь ответ: остальные достоверные пункты обрабатываются (ТЗ A6).
            dup_summary = "; ".join(
                f"item #{i}: повтор item #{j}" for i, j in outcome.duplicates[:5]
            )
            self.repo.log(
                "analysis_duplicate_items",
                f"session={session.id} duplicates={len(outcome.duplicates)} {dup_summary}",
            )

        verified = sorted(outcome.verified, key=lambda v: v.index)
        if not verified and state == RUN_FAILED:
            # Пункты были, но НИ ОДИН не подтверждён: ответ недостоверен целиком.
            # Вопросы/опросы не создаются, диагностика фиксируется, статус
            # «отказ» пишется как при обычном сбое анализа (ТЗ A6).
            self.repo.finish_analysis_run(
                run_id,
                state=RUN_FAILED,
                raw_response=raw_response,
                validation_report=outcome.unverified_summary() or "",
                error_code="no_verified_items",
                at=now,
            )
            self.repo.log(
                "analysis_empty_items",
                f"session={session.id} llm={llm_mode} unverified={len(unverified_rows)}",
            )
            if mark_failure:
                self._mark_analysis_failed(
                    session,
                    LLMError(
                        "LLM: ни один пункт ответа не подтверждён по источнику"
                        + (f" — {outcome.unverified_summary()}" if unverified_rows else "")
                    ),
                    now,
                )
            return {
                "created": 0,
                "kept": 0,
                "state": RUN_FAILED,
                "unverified": len(unverified_rows),
                "unverified_reasons": outcome.unverified_summary(),
                "model": result.model,
                "llm_mode": llm_mode,
                "skipped": "no_verified_items",
                "run_id": run_id,
            }
        if not verified:
            # Валидный пустой ответ: модель не нашла ни одного пункта. Это не
            # отказ схемы — событие журналируется, сессия завершает анализ.
            self.repo.log("analysis_empty_items", f"session={session.id} llm={llm_mode}")

        rows: list[dict] = []
        for local_no, v in enumerate(verified, start=1):
            item = v.item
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
            rows.append(
                {
                    "local_no": local_no,
                    "source_anchor": f"block:{self._anchor_of(text, item.quote)}",
                    "source_text": item.quote,
                    "category": category,
                    "assignee_id": assignee_id,
                    "assignee_name": assignee_name,
                    "owner_guess": item.owner,
                    "owner_confidence": item.confidence,
                    "llm_notes": item.notes,
                    # семантические гипотезы модели (ТЗ A2): для ручного
                    # протокола (исходное состояние — отдельно, срок — при наличии)
                    "reported_state": _enum_value(item.reported_state),
                    "decision_state": _enum_value(item.decision_state),
                    "due_date": item.due_date,
                    "status": status,
                    # Идентичность источника при повторном анализе (ТЗ C6):
                    # id сообщения + проверенный диапазон. Одинаковый текст в
                    # разных сообщениях сюда не схлопывается.
                    "source_message_id": v.message_id,
                    "quote_start": v.start,
                    "quote_end": v.end,
                }
            )
        heading_mid = self._heading_message_id(corpus)
        anchor_mid = heading_mid or (corpus.message_ids[-1] if corpus.message_ids else None)
        anchor_chat = next(
            (m.chat_id for m in reversed(corpus.messages) if m.message_id == anchor_mid), None
        )
        session_fields: dict = {
            "analysis_done": True,
            "state": SessionState.COLLECTING,
            "llm_mode": llm_mode,
        }
        if anchor_mid is not None:
            session_fields["protocol_message_id"] = anchor_mid
            session_fields["protocol_chat_id"] = anchor_chat
        if reanalysis:
            # ПОВТОРНЫЙ анализ (ТЗ C6): прежние ответы/статусы сохраняются,
            # добавляются только новые вопросы; опросы — лишь новым ответственным.
            merged = self.repo.merge_analysis(session.id, rows, session_fields, at=now)
            created = int(merged["created"])
            kept = int(merged["kept"])
            new_keys = set(merged.get("new_keys") or ())
            new_rows = self._rows_with_new_keys(rows, new_keys)
            merge_ambiguous = list(merged.get("ambiguous") or [])
            if merge_ambiguous:
                # НЕОДНОЗНАЧНОЕ сопоставление при повторном анализе: несколько
                # новых пунктов претендуют на один источник. Прежние ответы и
                # назначения сохранены, повторных опросов нет, а спорные пункты
                # уходят в реестр неподтверждённых — на административную проверку.
                unverified_rows.extend(_ambiguous_registry_rows(merge_ambiguous))
                self.repo.replace_unverified_items(session.id, run_id, unverified_rows)
                if state == RUN_COMPLETE:
                    state = RUN_PARTIAL  # есть пункты, требующие проверки
                self.repo.log(
                    "analysis_ambiguous_items",
                    f"session={session.id} ambiguous={len(merge_ambiguous)}",
                )
        else:
            created = self.repo.commit_analysis(session.id, rows, session_fields, at=now)
            kept = 0
            new_rows = rows
        # Якоря вопросов (block:<i>) построены по ЭТОМУ корпусу: фиксируем его
        # в meta, чтобы публикация строила документ по тому же тексту. Иначе
        # правка/новое сообщение после анализа сдвинули бы нумерацию блоков и
        # статусы приклеились бы к чужим пунктам.
        self.repo.meta_set(
            f"corpus_snapshot:{session.id}",
            json.dumps(corpus.to_snapshot(), ensure_ascii=False),
        )
        # УСПЕХ очищает диагностику отказа, но НЕ отметку автоматической попытки
        # при ручном запуске (ТЗ A7: ручные прогоны не восстанавливают право на
        # второй автоматический вызов).
        self._clear_analysis_failure(session.id)
        if not manual:
            self._mark_analysis_attempt(session.id, now)
        # аудит: из каких сообщений собран проанализированный текст (весь корпус)
        self.repo.log(
            "analysis_corpus",
            f"session={session.id} messages={list(corpus.message_ids)} "
            f"chars={len(text)} llm_chars={len(corpus.llm_text)}",
        )
        self.repo.log(
            "analysis_done",
            f"session={session.id} items={len(verified)} unverified={len(unverified_rows)} "
            f"questions={created} kept={kept} state={state} llm={llm_mode} model={result.model}",
        )
        self.repo.finish_analysis_run(
            run_id,
            state=state,
            raw_response=raw_response,
            validation_report=outcome.unverified_summary(),
            usage_json=getattr(result, "usage_json", None),
            model=result.model,
            at=now,
        )
        fresh = self.repo.get_session(session.id) or session
        await self._after_analysis(fresh, now, new_rows=new_rows)
        if state == RUN_PARTIAL and unverified_rows:
            # ТЗ A6: неподтверждённые пункты не исчезают без диагностического
            # следа — суперадмин получает уведомление с количеством и причинами.
            await self._notify_unverified(session, unverified_rows)
        return {
            "created": created,
            "kept": kept,
            "state": state,
            "unverified": len(unverified_rows),
            "unverified_reasons": outcome.unverified_summary(),
            "duplicates": len(outcome.duplicates),
            "model": result.model,
            "llm_mode": llm_mode,
            "run_id": run_id,
        }

    def _has_existing_questions(self, session_id: int) -> bool:
        row = self.repo.conn.execute(
            "SELECT 1 FROM questions WHERE session_id=? LIMIT 1", (session_id,)
        ).fetchone()
        return row is not None

    @staticmethod
    def _row_key(r: dict) -> str:
        """Ключ идентичности СТРОКИ вопроса (после анализа) — единый с Repo."""
        from .storage import _quote_key

        return _quote_key(
            r.get("source_text"),
            r.get("source_anchor"),
            r.get("source_message_id"),
            r.get("quote_start"),
            r.get("quote_end"),
            r.get("category"),
            r.get("assignee_name"),
        )

    @staticmethod
    def _question_key(q) -> str:
        """Ключ идентичности СОХРАНЁННОГО вопроса — единый с Repo."""
        from .storage import _quote_key

        return _quote_key(
            q.source_text,
            q.source_anchor,
            q.source_message_id,
            q.quote_start,
            q.quote_end,
            q.category,
            q.assignee_name,
        )

    @staticmethod
    def _rows_with_new_keys(rows: list[dict], new_keys: set[str]) -> list[dict]:
        """Оставить только строки ДОБАВЛЕННЫХ вопросов (для рассылки новым ответственным).

        Совпавшие по источнику строки в БД уже есть: прежние опросы и ответы
        остаются в силе, неизменённые задачи повторно не рассылаются (ТЗ C6).
        """
        if not new_keys:
            return []
        return [r for r in rows if SessionFlow._row_key(r) in new_keys]

    @staticmethod
    def _anchor_of(text: str, quote: str) -> int:
        """Индекс блока разбиения, в котором находится подтверждённая цитата."""
        from .parser import locate_quote

        anchor = locate_quote(text, quote)
        return int(anchor) if anchor is not None else 0

    def _heading_message_id(self, corpus) -> int | None:
        """message_id сообщения с шапкой протокола в корпусе (аудит), иначе None."""
        from .parser import starts_with_protocol_heading

        for m in corpus.messages:
            if starts_with_protocol_heading(m.text):
                return m.message_id
        return None

    def _analysis_attempt_spent(self, session_id: int) -> bool:
        """Автоматическая попытка анализа уже потрачена? (переживает рестарт)."""
        return (self.repo.meta_get(f"analysis_attempt:{session_id}") or "") != ""

    def _mark_analysis_attempt(self, session_id: int, now: datetime) -> None:
        """Атомарно отметить потраченную попытку ДО сетевого вызова LLM.

        Именно это делает запрет повторов реальным: если процесс убит (SIGKILL)
        между отправкой запроса и сохранением отказа, отметка уже в SQLite и
        повторный автоматический вызов невозможен. Вставка идемпотентна
        (ON CONFLICT DO NOTHING): первый вызов фиксируется, повтор — нет.
        """
        with self.repo.tx() as c:
            c.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                (f"analysis_attempt:{session_id}", iso(now) or ""),
            )

    def _clear_analysis_failure(self, session_id: int) -> None:
        """Сброс отметок отказа/попытки/диагностики при успехе или новом протоколе."""
        with self.repo.tx() as c:
            c.execute(
                "DELETE FROM meta WHERE key IN (?,?) OR key LIKE ?",
                (
                    f"analysis_attempt:{session_id}",
                    f"analysis_failed_at:{session_id}",
                    f"analysis_failed_notified:{session_id}:%",
                ),
            )

    def _mark_analysis_failed(self, session: Session, exc: LLMError, now: datetime) -> None:
        """Честный отказ: протокол сохранён, успех не зафиксирован, опросов нет.

        llm_mode и время попытки записываются ОДНОЙ транзакцией. Отметка о
        потраченной попытке (analysis_attempt) уже стоит с ДО вызова — отказ её
        только фиксирует; автоматических повторов после неё нет.
        """
        with self.repo.tx() as c:
            c.execute(
                "UPDATE sessions SET llm_mode='analysis_failed' WHERE id=?", (session.id,)
            )
            c.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"analysis_failed_at:{session.id}", iso(now) or ""),
            )
        self.repo.log(
            "analysis_failed",
            f"session={session.id} model={self.llm.model_name} error={exc}",
        )
        log.error(
            "анализ сессии %s не удался (%s): успех не зафиксирован, опросы не рассылаются",
            session.id,
            exc,
        )

    async def _after_analysis(
        self, session: Session, now: datetime, new_rows: list[dict] | None = None
    ) -> None:
        """Единый пост-анализ: опросы + запросы неизвестных имён (D03/D04).

        `new_rows` — строки вопросов, ДОБАВЛЕННЫХ этим прогоном. При повторном
        анализе (ТЗ C6) опросы уходят ТОЛЬКО ответственным новых задач:
        неизменённые задачи повторно не рассылаются, прежние экраны не мигают.
        При первом анализе `new_rows` — все вставленные вопросы (None = все).
        """
        await self._send_polls(session, new_rows)
        await self._create_name_requests(session, now, new_rows)

    def _resolve_assignee(
        self, owner: str | None, candidates: list[str], members
    ) -> tuple[int | None, str | None]:
        """ЕДИНСТВЕННАЯ роль Python в назначении ответственного: сопоставить
        имя, ВЫБРАННОЕ LLM, с Telegram ID действующего коммунара.

        - owner is None -> (None, None): Python не назначает ответственного сам
          (никаких «кандидатов» и эвристик — семантика только за LLM);
        - owner не найден среди участников -> (None, owner): имя сохраняем
          дословно, включается механизм уточнения «Кто это?» (§28–29);
        - candidates здесь игнорируются: по контракту это имена, которые
          модель РАССМАТРИВАЛА и ОТКЛОНИЛА, а не список для автоназначения.
        """
        if not owner:
            return None, None
        del candidates  # семантическое решение только за LLM (см. docstring)
        from .matcher import match_name

        # D02/D05: закрытый список — совпадение ищем ТОЛЬКО среди ACTIVE
        # (list_active_members исключает PENDING/ARCHIVED и синтетические id).
        members = self.repo.list_active_members() or members
        refs = members_to_refs(members)
        ref = match_name(owner, refs)
        if ref is not None:
            for m in members:
                if m.display_name == ref.display_name:
                    return m.tg_user_id, m.display_name
        return None, owner  # исполнитель не зарегистрирован — храним имя как есть

    # ==== рассылка опросов ====
    def _my_tasks(self, session_id: int, user_id: int) -> list[Question]:
        """Задачи пользователя в сессии (не «не задача»), по порядку local_no."""
        return [
            q
            for q in self.repo.list_questions(session_id)
            if q.assignee_id == user_id and q.category == Category.TASK and not q.not_task
        ]

    async def _send_polls(self, session: Session, new_rows: list[dict] | None = None) -> None:
        """D03: каждому участнику с назначенными задачами — его ПЕРВЫЙ
        неотвеченный вопрос (UI-01), без команды и без /start (§10, E2E-01).
        Доставка — через ui_state (edit актуального сообщения, без второй
        клавиатуры); участников без задач не трогаем; ARCHIVED/PENDING
        исключены через list_active_members (D05).

        Задачи НЕ переадресуются на инициатора теста: чужая задача остаётся
        за своим исполнителем, просто личный опрос ему не отправляется
        (см. _test_dm_allowed).

        `new_rows` — вопросы, добавленные ЭТИМ прогоном (ТЗ C6): при повторном
        анализе опрос получают только ответственные НОВЫХ задач, неизменённые
        задачи повторно не рассылаются (прежние экраны не мигают).
        """
        only_users: set[int] | None = None
        if new_rows is not None:
            only_users = {
                int(r["assignee_id"]) for r in new_rows if r.get("assignee_id") is not None
            }
            if not only_users:
                return  # новых задач с исполнителем нет — рассылать нечего
        for member in self.repo.list_active_members():
            if only_users is not None and member.tg_user_id not in only_users:
                continue
            mine = self._my_tasks(session.id, member.tg_user_id)
            if not mine:
                continue  # опрос не отправляется: вопросов нет (§10)
            if not self._test_dm_allowed(session, member.tg_user_id):
                continue
            screen, state = self._poll_screen(mine)
            await self._deliver_screen(session, member.tg_user_id, screen, state)

    def _test_dm_allowed(self, session: Session, user_id: int) -> bool:
        """Можно ли слать ЛИЧНОЕ сообщение (опрос/whois) этому пользователю.

        Ручной тестовый режим с SECRETARY_TEST_ONLY использует ту же группу
        Telegram, что и обычный цикл: реальные коммунары зарегистрированы в боте.
        Личные опросы и уточнения «Кто это?» в тестовой сессии уходят ТОЛЬКО
        инициатору теста — остальных не беспокоим (иначе реальные люди получают
        опросы по тестовому протоколу). Задачи при этом никому не переадресуются.
        Явное разрешение (SECRETARY_TEST_DM_ALL=yes) рассылает опросы всем
        участникам — только когда тест проводится на отдельном наборе людей.
        Обычный цикл и обычные (не test_only) тестовые сессии не затронуты.
        """
        settings = self.settings
        if settings is None or not getattr(session, "is_test", False):
            return True
        if not getattr(settings, "test_only", False):
            return True
        if getattr(settings, "test_dm_all_members", False):
            return True  # явное разрешение на тестовую рассылку всем
        initiator = settings.test_initiator_id
        if initiator is None or user_id == initiator:
            return True
        self.repo.log(
            "test_dm_skipped", f"session={session.id} user={user_id} reason=not_initiator"
        )
        return False

    @staticmethod
    def _poll_screen(mine: list[Question]) -> tuple[Screen, dict]:
        """Экран опроса по очереди задач пользователя: первый неотвеченный
        вопрос (UI-01) или UI-02 «Мои вопросы», если отвечены все."""
        from .ui import screens

        first_open = next((q for q in mine if q.status == Status.NO_ANSWER), None)
        if first_open is None:
            screen = screens.questions_list_screen(
                [(q.id, screens.title_of(q), q.status.icon) for q in mine]
            )
            return screen, {"s": "qs", "page": 0}
        idx = mine.index(first_open) + 1
        return screens.question_screen(first_open, idx, len(mine)), {
            "s": "q",
            "qid": first_open.id,
            "ver": first_open.version,
        }

    @staticmethod
    def _stats(mine: list[Question]) -> dict:
        answered = [q for q in mine if q.status != Status.NO_ANSWER]
        return {"total": len(mine), "done": len(answered), "open": len(mine) - len(answered)}

    async def _retire_old_message(self, user_id: int, old_mid: int) -> None:
        """Старое сообщение больше не актуально (фолбэк на новое): удалить
        (Telegram даёт ≤48 ч), иначе снять клавиатуру. Ошибки глушим (K03):
        ui_state уже указывает на новое сообщение, старые callback'и
        отклоняются сами (is_actual_message)."""
        try:
            await self.api.delete_message(user_id, old_mid)
            return
        except Exception:
            pass
        with contextlib.suppress(Exception):
            edit_kb = getattr(self.api, "edit_message_reply_markup", None)
            if edit_kb is not None:
                await edit_kb(user_id, old_mid, None)

    async def _deliver_screen(
        self, session: Session, user_id: int, screen, state: dict | None = None
    ) -> None:
        """Доставить экран опроса через ui_state — единый источник правды об
        актуальном сообщении пользователя (B-пакет: без отдельных sendMessage
        с дублирующей клавиатурой).

        - цель edit — ui_state.message_id (fallback: прежний message_id из
          poll_delivery, если ui_state ещё пуст);
        - «message is not modified» — экран уже показан, это успех;
        - незавершённый ввод (cm/cmst/wusr, §22): доставка ОТКЛАДЫВАЕТСЯ —
          poll_delivery остаётся pending без инкремента attempts (ретрай не
          «сгорает»), вопрос показывается после завершения ввода;
        - edit не удался -> НОВОЕ сообщение; его ID сохраняется в ui_state И
          poll_delivery, старое удаляется (≤48 ч) или лишается клавиатуры.
        """
        st = self.repo.get_ui_state(user_id)
        cur = (st.get("screen") or {}).get("s")
        if cur in INPUT_STATES:
            delivery = self.repo.poll_delivery(session.id, user_id)
            self.repo.upsert_poll_delivery(
                session.id, user_id, "pending", attempts=(delivery or {}).get("attempts") or 0
            )
            log.info(
                "опрос %s/%s отложен: незавершённый ввод (%s) — очередь §22",
                session.id,
                user_id,
                cur,
            )
            return
        ui_mid = st.get("message_id")
        delivery = self.repo.poll_delivery(session.id, user_id)
        prev_mid = ui_mid or (delivery or {}).get("message_id")
        keyboard = _kb(screen.keyboard)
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
            if prev_mid:
                # новый ID зафиксирован (upsert выше): старое сообщение больше
                # не актуально — удалить (≤48 ч), иначе снять клавиатуру
                await self._retire_old_message(user_id, prev_mid)
        self.repo.upsert_poll_delivery(session.id, user_id, "sent", message_id=mid)
        self.repo.set_member_dm_ok(user_id, True)
        # доставленный экран и ЕСТЬ актуальное UI-сообщение: ui_state —
        # единый источник правды, пишем безусловно (state при этом меняется)
        self.repo.set_ui_state(user_id, user_id, mid, state or {"s": "main"})

    async def _retry_polls(self, session: Session) -> None:
        for row in self.repo.list_poll_delivery(session.id):
            if row["status"] in ("pending", "failed") and row["attempts"] < 3:
                member = self.repo.get_member(row["user_id"])
                if member is None or member.membership_state is not MembershipState.ACTIVE:
                    continue  # D05: архивных/ожидающих не опрашиваем
                mine = self._my_tasks(session.id, member.tg_user_id)
                if not mine:
                    continue
                screen, state = self._poll_screen(mine)
                await self._deliver_screen(session, member.tg_user_id, screen, state)

    # ==== запросы неизвестных имён (D04, §28–29) ====
    async def _create_name_requests(
        self, session: Session, now: datetime, new_rows: list[dict] | None = None
    ) -> None:
        """После анализа: вопросы с именем, но без зарегистрированного
        исполнителя, порождают запросы «Кто это?» (UI-17, INV-11: дедуп по
        (session, norm_name) в Repo). Получатели — только свободные: БЕЗ
        активных неотвеченных вопросов (§22.1: не прерывать собственный опрос).
        Отправившему экран whois-запроса message_id пишется в recipient-строку.

        `new_rows` — вопросы, добавленные ЭТИМ прогоном (ТЗ C6): при повторном
        анализе запросы «Кто это?» открываются только по новым задачам, а не
        заново по всем прежним (INV-11 дедуплицирует имена внутри Repo, но
        повторная доставка whois-экранов прежним получателям не нужна).
        """
        from .recognize import create_request_for_name, norm_name

        questions = self.repo.list_questions(session.id)
        if new_rows is not None:
            keys = {self._row_key(r) for r in new_rows}
            questions = [q for q in questions if self._question_key(q) in keys]
        # §28: назначение исполнителя существует только у ЗАДАЧ; упоминание
        # человека в обсуждении/решении (owner_guess) — не назначение, whois
        # по нему не открывается.
        pending = [
            q
            for q in questions
            if q.assignee_id is None
            and q.category == Category.TASK
            and not q.not_task
            and (q.assignee_name or q.owner_guess)
        ]
        if not pending:
            return
        busy: set[int] = set()
        for member in self.repo.list_active_members():
            mine = [
                q
                for q in questions
                if q.assignee_id == member.tg_user_id
                and q.category == Category.TASK
                and not q.not_task
                and q.status == Status.NO_ANSWER
            ]
            if mine:
                busy.add(member.tg_user_id)  # свой опрос важнее whois-очереди (§22.1)

        # уникальные имена в порядке появления (INV-11 внутри Repo)
        seen_names: set[str] = set()
        for q in pending:
            name = q.assignee_name or q.owner_guess
            norm = norm_name(name or "")
            if not norm or norm in seen_names:
                continue
            seen_names.add(norm)
            rid, created = await create_request_for_name(
                self.repo, self.clock, session.id, name or ""
            )
            if rid is None:
                continue  # доступных получателей нет — имя остаётся неразрешённым
            if created:
                self.repo.link_questions_to_request(
                    [
                        x.id
                        for x in pending
                        if norm_name(x.assignee_name or x.owner_guess or "") == norm
                    ],
                    rid,
                )
                self.repo.log(
                    "name_request_created",
                    f"session={session.id} request={rid} name={name!r}",
                )
            await self._deliver_whois(session, rid, now, skip=busy)

    async def _deliver_whois(
        self, session: Session, rid: int, now: datetime, skip: set[int] | None = None
    ) -> None:
        """Разослать экран whois получателям запроса, свободным от опроса (§22.1).

        message_id отправленного экрана сохраняется в name_request_recipients
        (контроллер edit-ит именно его); при сбое доставки получатель остаётся
        waiting с message_id=NULL — повтор возможен на следующем тике COLLECTING.
        Уже доставленным (message_id есть) экран не отправляется вторично:
        две активные клавиатуры запрещены (§22). Получателю с незавершённым
        вводом (cm/cmst/wusr, §22) экран откладывается до конца ввода.
        """
        from .ui import screens

        skip = skip or set()
        req = self.repo.get_name_request(rid)
        if req is None or req.state.value != "open":
            return  # закрыт (ответ/дедлайн) — рассылать нечего
        recipients = self.repo.list_recipients(rid)
        members = self.repo.list_active_members()
        for r in recipients:
            uid = r["user_id"]
            if r["state"] != "waiting" or uid in skip or r["message_id"]:
                continue
            if not self._test_dm_allowed(session, uid):
                continue  # тестовая сессия TEST_ONLY: не беспокоим реальных людей
            member = next((m for m in members if m.tg_user_id == uid), None)
            if member is None:
                continue  # D05: не-ACTIVE (архив/синтетический) не получает
            # Экран whois уже показан этому пользователю (контроллер после его
            # опроса, §22.1, или /start §22.3): вторая клавиатура запрещена
            # (§22) — фиксируем его message_id в строке получателя и идём дальше.
            st = self.repo.get_ui_state(uid)
            scr_st = st.get("screen") or {}
            if (
                scr_st.get("s") == "whois"
                and int(scr_st.get("rid") or 0) == rid
                and st.get("message_id")
            ):
                self.repo.set_recipient(rid, uid, message_id=st["message_id"])
                continue
            if scr_st.get("s") in INPUT_STATES:
                continue  # §22: незавершённый ввод важнее — экран придёт позже
            screen = screens.whois_screen(req, members, 0)
            mid = await self._send_dm_screen(uid, screen, req_id=rid)
            if mid is not None:
                self.repo.set_recipient(rid, uid, message_id=mid)
                # экран становится актуальным UI-сообщением получателя:
                # без этого callback кнопок whois отклоняется как «устаревший» (K01/K02)
                self.repo.set_ui_state(uid, uid, mid, {"s": "whois", "rid": rid, "page": 0})

    async def _send_dm_screen(
        self, user_id: int, screen, req_id: int | None = None
    ) -> int | None:
        """Отправить экран в личку: сначала edit актуального UI-сообщения
        (без второй клавиатуры), при сбое — новое сообщение (его ID фиксируется
        в ui_state ДО удаления старого).

        Возвращает message_id или None при сбое (без записи ложной доставки).
        """
        from .scheduler import _kb

        st = self.repo.get_ui_state(user_id)
        prev_mid = st.get("message_id")
        if prev_mid:
            try:
                await self.api.edit_message_text(
                    user_id, prev_mid, screen.text, _kb(screen.keyboard)
                )
                self.repo.set_member_dm_ok(user_id, True)
                return prev_mid
            except Exception as exc:
                if _is_not_modified(exc):
                    return prev_mid  # экран уже показан — успех
                log.info("edit whois-экрана %s не удался (%s): новое сообщение", prev_mid, exc)
        try:
            msg = await self.api.send_message(user_id, screen.text, _kb(screen.keyboard))
            mid = msg["message_id"]
        except Exception as exc:  # TelegramError/сеть: повторим на следующем тике
            self.repo.log("whois_delivery_failed", f"user={user_id} error={exc}")
            return None
        # новый ID фиксируем ДО удаления старого (атомарность K03)
        if req_id is not None:
            self.repo.set_ui_state(user_id, user_id, mid, {"s": "whois", "rid": req_id, "page": 0})
        if prev_mid:
            await self._retire_old_message(user_id, prev_mid)
        self.repo.set_member_dm_ok(user_id, True)
        return mid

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
        from .publisher import deliver_one, enqueue_final, enqueue_notice
        from .recognize import expire_requests
        from .renderer import build_final_document

        session = self.repo.get_session(session.id) or session
        if session.state in (SessionState.CLOSED, SessionState.CLOSED_NO_PROTOCOL):
            return
        # §29.6: открытые whois-запросы закрываются — публикацию нельзя удерживать
        expired = await expire_requests(self.repo, self.clock, session.id)
        if expired:
            self.repo.log("name_requests_expired", f"session={session.id} count={expired}")
        # Итоговый документ строится по ВСЕМУ захваченному недельному корпусу
        # (не по выбранному «главному» протоколу): исходный текст сохраняется
        # полностью, без молчаливого отбрасывания сообщений.
        corpus = self._publication_corpus(session)
        questions = self.repo.list_questions(session.id)
        snap = snapshot_questions(questions, session, now)
        snap["protocol_text"] = corpus.source_text
        snap["corpus"] = corpus.to_snapshot()
        snap["poll_delivery"] = self._poll_delivery_snapshot(session.id)
        snap["test_only"] = bool(session.is_test and self.settings.test_only)
        if corpus.messages:
            snap["protocol_chat_id"] = corpus.messages[0].chat_id
            snap["protocol_message_id"] = corpus.messages[-1].message_id
        created = self.repo.save_snapshot(session.id, snap, now)  # один раз (уникальность)
        if not created:
            # снимок уже зафиксирован ранее (сбой после 21:30, повтор закрытия):
            # публикуем ИМЕННО снимок, живые изменения после дедлайна не попадают
            saved = self.repo.get_snapshot(session.id)
            if saved is not None:
                snap = saved
        self.repo.update_session(session.id, snapshot_taken=True)

        # Корпус есть, но анализа не было: сессия так и осталась в
        # AWAITING_PROTOCOL (LLM отказал либо анализ не запускался). Такой
        # корпус НЕЛЬЗЯ подавать как успешно проанализированный итог:
        # публикуем явную диагностику; исходный корпус и снимок сохранены,
        # сессия закрывается без финального документа. Сессия в COLLECTING сюда
        # не попадает: её анализ успешен.
        if (
            not corpus.is_empty
            and session.state == SessionState.AWAITING_PROTOCOL
            and not session.analysis_done
        ):
            await self._notify_analysis_failed(
                session,
                text=ANALYSIS_INCOMPLETE_TEXT if questions else ANALYSIS_FAILED_TEXT,
                kind="analysis_incomplete" if questions else "analysis_failed",
            )
            self.repo.update_session(
                session.id, state=SessionState.CLOSED_NO_PROTOCOL, closed_at=now
            )
            self.repo.log(
                "closed_analysis_failed",
                f"session={session.id} llm={session.llm_mode} questions={len(questions)}",
            )
            return

        if corpus.is_empty and not questions:
            enqueue_notice(self.repo, session.id, NO_PROTOCOL_TEXT, kind="notice")
            await self._deliver_notice(session)
            self.repo.update_session(
                session.id, state=SessionState.CLOSED_NO_PROTOCOL, closed_at=now
            )
            self.repo.log("closed_no_protocol", f"session={session.id}")
            return

        doc = build_final_document(snap)
        enqueue_final(self.repo, session.id, doc, use_rich=self.settings.use_rich)
        delivered = False
        for row in self.repo.outbox_by_session(session.id):
            if row["kind"] not in ("final_protocol", "final_protocol_part"):
                continue
            if row["status"] != "pending":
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

    async def flush_outbox(self) -> None:
        """Доставить ожидающие элементы outbox (payload может задавать адрес)."""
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
                # Прогоны анализа/реестр неподтверждённых/ручные публикации —
                # сессионные данные: после закрытия и подтверждённой доставки
                # они не должны переживать очистку (ТЗ A5/A6/D5, сессионность).
                c.execute("DELETE FROM analysis_runs WHERE session_id=?", (sid,))
                c.execute("DELETE FROM unverified_items WHERE session_id=?", (sid,))
                c.execute("DELETE FROM protocol_reports WHERE session_id=?", (sid,))
                c.execute(
                    "DELETE FROM meta WHERE key IN (?,?,?,?,?) OR key LIKE ?",
                    (
                        f"corpus_snapshot:{sid}",
                        f"analysis_attempt:{sid}",
                        f"analysis_failed_at:{sid}",
                        f"analysis_running:{sid}",
                        f"analysis_unverified_notified:{sid}",
                        f"analysis_failed_notified:{sid}:%",
                    ),
                )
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

        LLM — тот же, что настроен (реальный RouterAI при real/auto+ключ).
        При отказе анализа успех НЕ фиксируется: протокол сохранён, опросы
        не рассылаются, инициатор получает сообщение об ошибке. Повтор
        /test_start — явный повторный запуск (автоматических бесконечных
        повторов нет). Повтор команды при успешном анализе ничего не меняет.
        Возвращает текст для ответа инициатору.

        Долгий анализ выполняется фоновой задачей (не блокирует очередь
        пользователя, см. App._test_analysis): команда мгновенно отвечает
        «анализ выполняется», завершение придёт отдельным сообщением.
        """
        session = await self.test_ensure_session(now)
        session = self.repo.get_session(session.id) or session
        corpus = self._weekly_corpus(session)
        if corpus.is_empty:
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
        if self.test_analysis_running(session.id):
            return (
                f"Анализ сессии #{session.id} уже выполняется — ожидайте уведомления в этом топике."
            )
        return "started"

    def test_analysis_running(self, session_id: int) -> bool:
        """Идёт ли анализ тестовой сессии (флаг переживёт рестарт — в meta)."""
        return (self.repo.meta_get(f"analysis_running:{session_id}") or "") == "1"

    def _set_analysis_running(self, session_id: int, running: bool) -> None:
        key = f"analysis_running:{session_id}"
        if running:
            self.repo.meta_set(key, "1")
        else:
            with self.repo.tx() as c:
                c.execute("DELETE FROM meta WHERE key=?", (key,))

    async def run_test_analysis_detached(self, session_id: int, now: datetime) -> None:
        """Полный анализ тестовой сессии БЕЗ ожидания вызывающим.

        Флаг analysis_running:<sid> в meta ставится ДО сетевого вызова LLM и
        снимается после: повторный /test_start получает немедленный отказ,
        рестарт посреди анализа видит флаг и не стартует второй (дорогие
        запросы не дублируются; зависший флаг чистится в test_start, когда
        задача не жива — App контролирует свои задачи).
        Транзакции SQLite не удерживаются во время сетевого ожидания: между
        шагами repo открывает/закрывает их сам.

        Итог анализа (успех ИЛИ отказ) уходит инициатору ЧЕРЕЗ ОЧЕРЕДЬ
        (outbox), а не прямым send_message: реальный дефект — сетевой отказ
        отправки порождал «Task exception was never retrieved» и терял
        результат. Запись живёт в БД до подтверждённой доставки и
        повторяется на тиках (см. flush_outbox); повторного LLM-вызова при
        этом НЕ происходит — результат зафиксирован текстом в очереди.
        """
        session = self.repo.get_session(session_id)
        if session is None or session.analysis_done:
            return
        if self.test_analysis_running(session_id):
            return
        self._set_analysis_running(session_id, True)
        try:
            try:
                result = await self.run_analysis(session, now, manual=True)
                created = result.get("created", 0)
                model = result.get("model", "?")
                text = (
                    f"✅ Тест-анализ выполнен: вопросов {created}, модель {model}. "
                    "Ответьте на вопросы в личке. Завершение: /test_finish"
                )
            except Exception as exc:
                log.exception("тест-анализ сессии %s не удался", session_id)
                text = (
                    f"❌ Анализ не выполнен: {exc}. Протокол сохранён; повторите /test_start."
                )
            try:
                await self._notify_test_outcome(session_id, text)
            except Exception:
                # уведомление не удалось поставить в очередь (сбой БД): фоновая
                # задача не должна завершаться необработанным исключением
                log.exception(
                    "не удалось поставить/доставить уведомление тест-анализа сессии %s",
                    session_id,
                )
        finally:
            self._set_analysis_running(session_id, False)

    async def _notify_test_outcome(self, session_id: int, text: str) -> None:
        """Сообщить инициатору итог тест-анализа через outbox (устойчиво к сети).

        Постановка идемпотентна (enqueue_notice дедуплицирует по тексту),
        доставка — немедленная попытка; при сбое запись остаётся pending и
        повторяется. Исключение наружу НЕ выпускается: сбой доставки не должен
        становиться необработанным исключением фоновой задачи.
        """
        from .publisher import deliver_one, enqueue_notice

        chat_id = self.settings.test_chat_id
        thread_id = self.settings.test_thread_id
        enqueue_notice(
            self.repo,
            session_id,
            text,
            kind="notice",
            chat_id=chat_id,
            thread_id=thread_id,
        )
        rows = [
            r
            for r in self.repo.outbox_by_session(session_id)
            if r["kind"] == "notice" and r["status"] == "pending"
        ]
        for row in rows:
            try:
                await deliver_one(
                    self.repo, self.api, row, chat_id or 0, thread_id, self.settings.use_rich
                )
            except Exception:
                # deliver_one оставляет запись pending; здесь — только защита
                # от утечки исключения из фоновой задачи
                log.exception("уведомление тест-анализа (outbox #%s) не доставлено", row["id"])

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

        from .publisher import deliver_one, enqueue_final
        from .recognize import expire_requests
        from .renderer import build_final_document

        # §29.6: открытые whois-запросы закрываются перед публикацией
        expired = await expire_requests(self.repo, self.clock, session.id)
        if expired:
            self.repo.log("name_requests_expired", f"session={session.id} count={expired}")
        # /test_finish использует ТОТ ЖЕ корпус-снимок, что и анализ: итоговый
        # документ строится по захваченному недельному корпусу тестового топика.
        corpus = self._publication_corpus(session)
        questions = self.repo.list_questions(session.id)
        snap = snapshot_questions(questions, session, now)
        snap["protocol_text"] = corpus.source_text
        snap["corpus"] = corpus.to_snapshot()
        snap["poll_delivery"] = self._poll_delivery_snapshot(session.id)
        snap["test_only"] = bool(session.is_test and self.settings.test_only)
        if corpus.messages:
            snap["protocol_chat_id"] = corpus.messages[0].chat_id
            snap["protocol_message_id"] = corpus.messages[-1].message_id
        created = self.repo.save_snapshot(session.id, snap, now)
        if not created:
            saved = self.repo.get_snapshot(session.id)
            if saved is not None:
                snap = saved
        self.repo.update_session(session.id, snapshot_taken=True)

        doc = build_final_document(snap)
        chat_id = self.settings.test_chat_id
        thread_id = self.settings.test_thread_id
        # Координаты теста пишутся В payload сразу: при сбое отправки запись
        # останется pending С адресом, и повтор (flush_outbox) не уйдёт в основной чат.
        enqueue_final(
            self.repo,
            session.id,
            doc,
            use_rich=self.settings.use_rich,
            chat_id=chat_id,
            thread_id=thread_id,
        )
        delivered = False
        for row in self.repo.outbox_by_session(session.id):
            if row["kind"] not in ("final_protocol", "final_protocol_part"):
                continue
            if row["status"] != "pending":
                continue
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


def _enum_value(value) -> str | None:
    """StrEnum -> str для хранения в SQLite (None остаётся None)."""
    if value is None:
        return None
    return getattr(value, "value", None) or str(value)


def _report_content_hash(text: str) -> str:
    """Стабильный хеш содержимого ручного протокола (ТЗ D5): сравнение версий."""
    import hashlib

    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _short_reason(exc: Exception, limit: int = 200) -> str:
    """Короткая причина без токенов/трассировки/содержимого корпуса (ТЗ C7)."""
    s = " ".join(str(exc).split())
    return s[:limit] if len(s) > limit else s


def _unverified_rows(outcome) -> list[dict]:
    """Строки реестра неподтверждённых пунктов (ТЗ A6) из результата проверки."""
    return [
        {
            "source_message_id": u.item.source_message_id,
            "quote": u.item.quote,
            "reason": u.reason,
            "category": getattr(u.item.category, "value", u.item.category),
            "title": u.item.title,
        }
        for u in outcome.unverified
    ]


def _ambiguous_registry_rows(rows: list[dict]) -> list[dict]:
    """Строки реестра для неоднозначных пунктов повторного анализа (ТЗ C6).

    Неоднозначный пункт НЕ становится вопросом и не рассылается: он попадает в
    отдельный реестр с причиной, где его увидит суперадмин (административная
    проверка). Прежние ответы и назначения при этом не затрагиваются.
    """
    out: list[dict] = []
    for r in rows:
        cat = r.get("category")
        out.append(
            {
                "source_message_id": r.get("source_message_id"),
                "quote": r.get("source_text") or "",
                "reason": (
                    "неоднозначное сопоставление при повторном анализе: "
                    "несколько пунктов претендуют на один фрагмент источника — "
                    "нужна административная проверка"
                ),
                "category": getattr(cat, "value", cat),
                "title": r.get("owner_guess") or None,
            }
        )
    return out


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
