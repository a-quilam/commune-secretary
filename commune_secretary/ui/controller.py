"""Машина экранов v2: /start, callback-кнопки, текстовый ввод, очередь экранов.

Правила (UX v2 §9, §22, инварианты K):
- у пользователя ровно одно актуальное интерактивное сообщение (ui_state);
- callback принимается только от АКТУАЛЬНОГО сообщения: message_id из
  callback == ui_state.message_id, иначе alert «⏳ Эти кнопки устарели»,
  без мутаций, экран перерисовывается в актуальном сообщении;
- действия над вопросом дополнительно проверяют: активная сессия COLLECTING,
  now < cycle_end, assignee == user, версия вопроса из callback;
- очередь экранов (§22): незавершённый ввод > текущий вопрос > запрос
  распознавания > следующий неотвеченный вопрос > «Мои вопросы» > главная.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field, replace
from typing import Protocol
from zoneinfo import ZoneInfo

from ..clock import DEFAULT_TZ, Clock
from ..domain import (
    STATUS_CODES,
    CallbackParseError,
    Category,
    ForwardEvent,
    Member,
    MembershipState,
    Question,
    Screen,
    Session,
    SessionState,
    Status,
    decode_cb,
)
from ..llm.base import LLMClient
from ..membership import is_admitted
from ..recognize import resolve_request
from ..roster import (
    add_member_by_username,
    admit_member,
    archive_member,
    list_archived,
    list_for_admin,
    list_pending_registered,
    restore_member,
)
from ..storage import Repo
from . import screens as scr
from .screens import WEEKDAYS_RU

log = logging.getLogger("secretary.ui.controller")

_STATUS_BY_CODE = {k: v for k, v in STATUS_CODES.items() if isinstance(v, Status)}

# «Контекстные» экраны незавершённого ввода (приоритет 1 очереди §22)
_EDIT_STATES = ("cm", "cmst", "wusr", "er", "fw", "add_member")
# состояния ui_state.screen.s, означающие незавершённый ввод пользователя
_INPUT_STATES = ("cm", "cmst", "wusr")


def _is_not_modified(exc: Exception) -> bool:
    """Telegram «message is not modified» — экран уже показывает этот текст."""
    s = str(exc).lower()
    return "not modified" in s or "message is not modified" in s


class UIClientPort(Protocol):
    """Порт Telegram. FakeApi из tests/fake_env совместим."""

    async def send_message(self, chat_id, text, reply_markup=None) -> dict: ...
    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None) -> dict: ...
    async def answer_callback_query(self, callback_query_id, text=None) -> dict: ...
    async def delete_message(self, chat_id, message_id) -> dict: ...


@dataclass
class CBResult:
    screen: Screen | None  # экран для редактирования основного сообщения
    alert: str | None = None  # уведомление callback
    dm: list[tuple[int, str]] = field(default_factory=list)  # личные уведомления (user_id, текст)
    delete: list[tuple[int, int]] = field(default_factory=list)  # (chat_id, message_id) удалить
    answered: bool = True  # нужно ли answer_callback_query
    dm_screens: list[tuple[int, Screen]] = field(default_factory=list)  # новые экраны в личку
    restore: list[tuple[int, Screen]] = field(default_factory=list)  # чьи экраны восстановить


@dataclass
class TextResult:
    screen: Screen | None = None
    delete: list[tuple[int, int]] = field(default_factory=list)
    keep_user_message: bool = False  # при ошибке сохранения True
    consumed: bool = True  # текст обработан ботом (иначе False — не наш)


def keyboard_of(screen: Screen) -> dict | None:
    """Screen -> Telegram reply_markup (inline_keyboard).

    K14: кнопка с label, начинающимся с «❌», получает style=danger (Telegram
    игнорирует неизвестные поля; K15: действие не зависит от стиля).
    """
    if not screen.keyboard:
        return None
    rows = []
    for row in screen.keyboard:
        buttons = []
        for b in row:
            btn = {"text": b.label, "callback_data": b.data}
            if b.label.startswith("❌"):
                btn["style"] = "danger"
            buttons.append(btn)
        rows.append(buttons)
    return {"inline_keyboard": rows}


class UIController:
    def __init__(
        self,
        repo: Repo,
        clock: Clock,
        llm: LLMClient,
        ui: UIClientPort,
        group_chat_id: int = -1002000,
        admin_id: int | None = None,
        admin_gate: bool = False,
    ):
        self.repo = repo
        self.clock = clock
        self.llm = llm
        self.ui = ui
        self.group_chat_id = group_chat_id
        self.admin_id = admin_id
        self.admin_gate = admin_gate
        self.settings: object | None = None  # roster.add_member_by_username читает через getattr
        self._dm_screens: list[tuple[int, Screen]] = []
        # Общий с App набор отвеченных callback_query.id (дедуп answerCallbackQuery):
        # App.__post_init__ подменяет его своим экземпляром.
        self.answered_cqs: set[str] = set()

    # ==== очередь вопросов пользователя ====
    def user_queue(self, user_id: int) -> list[Question]:
        """Вопросы пользователя в активной сессии: его ЗАДАЧИ (не «не задача»), по local_no."""
        sess = self.repo.active_session()
        if sess is None:
            return []
        return [
            q
            for q in self.repo.list_questions(sess.id)
            if q.assignee_id == user_id and not q.not_task and q.category == Category.TASK
        ]

    # ==== вспомогательные рендеры ====
    def _deadline_str(self, sess: Session | None) -> str:
        if sess is None:
            return "вторник, 21:30"
        msk = sess.cycle_end.astimezone(ZoneInfo(DEFAULT_TZ))
        return f"{WEEKDAYS_RU[msk.weekday()]}, {msk.hour:02d}:{msk.minute:02d}"

    def _session_ok(self) -> Session | None:
        """Активная сессия, в которой принимаются ответы."""
        sess = self.repo.active_session()
        if sess is None or sess.state != SessionState.COLLECTING:
            return None
        if self.clock.now() >= sess.cycle_end:
            return None
        return sess

    def _is_admin(self, user_id: int) -> bool:
        return self.admin_id is not None and user_id == self.admin_id

    def _gate_enabled(self) -> bool:
        """P0-допуск ВСЕГДА включён: саморегистрация не даёт рабочего доступа.

        Открытого режима без суперадмина больше нет. Даже если суперадмин не
        настроен, новый участник остаётся PENDING и не получает рабочие функции
        (допускать его некому). Рабочая служба без SECRETARY_ADMIN_USER_ID вообще
        не запускается — см. app.main: старт завершается понятной ошибкой.
        """
        return True

    def is_admitted(self, user_id: int | None) -> bool:
        """ЕДИНЫЙ допуск к рабочим функциям (P0): числовой id, ACTIVE или суперадмин.

        Регистрация сама по себе доступа не даёт: PENDING/ARCHIVED и
        незарегистрированные отсекаются. Проверка идёт на сервере для КАЖДОГО
        действия (команды, текст, кнопки) — скрытая кнопка не является защитой.
        """
        if user_id is None:
            return False
        m = self.repo.get_member(user_id)
        if m is None or m.tg_user_id is None or m.tg_user_id < 0:
            return False
        if m.membership_state is MembershipState.ARCHIVED:
            return False  # архивный не допускается никогда (ни при каком режиме)
        return is_admitted(m, self.admin_id)

    def admitted_ids(self) -> set[int]:
        """Допущенные к рабочим функциям: ACTIVE с реальным id + суперадмин."""
        ids = {m.tg_user_id for m in self.repo.list_active_members()}
        if self.admin_id is not None and self.repo.get_member(self.admin_id) is not None:
            ids.add(self.admin_id)
        return ids

    def _main(self, user_id: int) -> tuple[Screen, dict]:
        sess = self._session_ok()
        queue = self.user_queue(user_id)
        done = sum(1 for q in queue if q.status != Status.NO_ANSWER)
        stats = {
            "total": len(queue),
            "done": done,
            "open": len(queue) - done,
            "deadline_str": self._deadline_str(sess),
        }
        return scr.main_screen("", stats, sess is not None, is_admin=self._is_admin(user_id)), {
            "s": "main"
        }

    def _list(self, user_id: int, page: int = 0) -> tuple[Screen, dict]:
        queue = self.user_queue(user_id)
        items: list[tuple[int, str, str]] = []
        for q in queue:  # user_queue уже по local_no
            if q.status == Status.NO_ANSWER:
                items.append((q.id, scr.title_of(q), q.status.icon))
        for q in queue:
            if q.status != Status.NO_ANSWER:
                items.append((q.id, scr.title_of(q), q.status.icon))
        screen = scr.questions_list_screen(items, page)
        return screen, {"s": "qs", "page": page}

    def _help(self, user_id: int) -> tuple[Screen, dict]:
        return scr.help_screen("", True, is_admin=self._is_admin(user_id)), {"s": "hp"}

    def _name(self, user_id: int) -> tuple[Screen, dict]:
        m = self.repo.get_member(user_id)
        return scr.name_screen(m.display_name if m else "", m.name_variants if m else []), {
            "s": "nme"
        }

    def _name_edit(self, user_id: int) -> tuple[Screen, dict]:
        return scr.name_edit_screen(), {"s": "name"}

    def _question(self, user_id: int, qid: int) -> tuple[Screen, dict] | None:
        q = self.repo.get_question(qid)
        if q is None:
            return None
        return self._render_q(q, viewer=user_id)

    def _render_q(self, q: Question, viewer: int | None = None) -> tuple[Screen, dict]:
        queue = self.user_queue(q.assignee_id) if q.assignee_id else self.user_queue(viewer or 0)
        idx = queue.index(q) + 1 if q in queue else 0
        return scr.question_screen(q, idx, len(queue)), {"s": "q", "qid": q.id, "ver": q.version}

    def _comment_prompt(self, qid: int) -> tuple[Screen, dict] | None:
        q = self.repo.get_question(qid)
        if q is None:
            return None
        return scr.comment_prompt_screen(q), {"s": "cm", "qid": qid}

    def _members(self, user_id: int, qid: int, page: int) -> tuple[Screen, dict, str | None]:
        """UI-06: ACTIVE, кроме текущего ответственного; 2 в строке, ≤8/стр."""
        q = self.repo.get_question(qid)
        if q is None:
            screen, state = self._main(user_id)
            return screen, state, None
        members = [
            m for m in self.repo.list_active_members() if m.tg_user_id != (q.assignee_id or user_id)
        ]
        pages = max(1, -(-len(members) // scr.PER_PAGE))
        alert = None
        if page >= pages and page > 0:
            alert = "Дальше страниц нет"
        elif page < 0:
            alert = "Это первая страница"
        page = max(0, min(page, pages - 1))
        screen = scr.members_screen(q, members, page)
        return screen, {"s": "fw", "qid": qid, "ver": q.version, "page": page}, alert

    # ==== очередь экранов (§22) ====
    def build_resume_screen(self, user_id: int) -> Screen | None:
        """Экран по приоритетам §22 (для восстановления после перезапуска).

        1 незавершённый ввод (cm/cmst/wusr) → 2 текущий вопрос → 3 запрос
        распознавания → 4 следующий неотвеченный вопрос → 5 UI-02 → 6 главная.
        Возвращает None, если и главный экран показать нельзя (нет участника).
        """
        m = self.repo.get_member(user_id)
        if m is None:
            return None
        if not self.is_admitted(user_id):
            return None  # недоступен (не допущен): экраны не восстанавливаем
        st = self.repo.get_ui_state(user_id).get("screen") or {}
        s = st.get("s")
        if s in _INPUT_STATES:  # приоритет 1: не терять ввод
            if s == "cm" and st.get("qid") is not None:
                got = self._comment_prompt(int(st["qid"]))
                if got:
                    return got[0]
            if s == "cmst" and st.get("qid") is not None:
                got = self._comment_status(user_id, int(st["qid"]), st.get("draft") or "")
                if got:
                    return got[0]
            if s == "wusr" and st.get("rid") is not None:
                return scr.whois_username_screen(int(st["rid"]))
        queue = self.user_queue(user_id)
        first_open = next((q for q in queue if q.status == Status.NO_ANSWER), None)
        if first_open is not None:  # приоритет 2/4: текущий вопрос
            return self._render_q(first_open, viewer=user_id)[0]
        reqs = self.repo.list_open_requests_for(user_id)
        if reqs:  # приоритет 3: запрос распознавания
            return self._whois_screen(reqs[0], 0)
        if queue:  # приоритет 5: все отвечены
            return self._list(user_id)[0]
        return self._main(user_id)[0]  # приоритет 6

    def _whois_screen(self, req, page: int) -> tuple[Screen, dict]:
        members = self.repo.list_active_members()
        return scr.whois_screen(req, members, page), {
            "s": "whois",
            "rid": req.id,
            "page": page,
        }

    def _after_question_resolved(self, user_id: int) -> tuple[Screen, dict]:
        """Экран после обработки вопроса: отложенный опрос (§22), whois, если
        есть ожидающие запросы (§22.1), иначе следующий неотвеченный или UI-02."""
        got = self._pending_delivery_screen(user_id)
        if got is not None:
            return got
        reqs = self.repo.list_open_requests_for(user_id)
        if reqs:
            return self._whois_screen(reqs[0], 0)
        queue = self.user_queue(user_id)
        if queue and all(q.status != Status.NO_ANSWER for q in queue):
            return self._list(user_id)
        if queue:
            first_open = next(q for q in queue if q.status == Status.NO_ANSWER)
            return self._render_q(first_open, viewer=user_id)
        return self._list(user_id)

    def _pending_delivery_screen(self, user_id: int) -> tuple[Screen, dict] | None:
        """Отложенная доставка опроса (§22): вопрос, пришедший во время
        незавершённого ввода, показывается сразу после его завершения.

        poll_delivery в статусе pending (планировщик отложил доставку на время
        ввода) перекрывает «Мои вопросы»/старый вопрос — приоритет
        «следующий неотвеченный» §22. Сам poll_delivery контроллер НЕ пишет
        (K13): планировщик на ближайшем тике отредактирует это же сообщение
        (edit по ui_state) и подтвердит доставку.
        """
        sess = self.repo.active_session()
        if sess is None:
            return None
        delivery = self.repo.poll_delivery(sess.id, user_id)
        if delivery is None or delivery["status"] != "pending":
            return None
        queue = self.user_queue(user_id)
        if not queue:
            return None
        first_open = next((q for q in queue if q.status == Status.NO_ANSWER), None)
        if first_open is not None:
            return self._render_q(first_open, viewer=user_id)
        return self._list(user_id)

    # ==== /start (§22.3) ====
    async def handle_start(self, tg_user: dict, chat_id: int) -> tuple[Screen, bool]:
        """Регистрация + выбор экрана по приоритетам §22.3.

        Регистрация разрешена всем, но САМА ПО СЕБЕ доступа не даёт: рабочие
        функции открываются только допущенным (ACTIVE) — их добавил суперадмин
        через меню администрирования. Новый посторонний регистрируется как
        PENDING и видит экран «доступ ещё не подтверждён».

        Возвращает (screen, is_main): is_main=True — экран отправляется
        вызывающей стороной как основное UI-сообщение.
        """
        uid = int(tg_user["id"])
        first = (tg_user.get("first_name") or "").strip()
        last = (tg_user.get("last_name") or "").strip()
        display = " ".join(x for x in (first, last) if x) or tg_user.get("username") or "Сосед"
        username = tg_user.get("username")
        existing = self.repo.get_member(uid)

        # привязка PENDING-записи по username (добавлена админом заранее):
        # уникальность Telegram-username = подтверждение личности, /start
        # завершает регистрацию и сразу даёт допуск (действие админа)
        if existing is None and username:
            pending = self.repo.get_member_by_username(username)
            if pending is not None and pending.tg_user_id < 0:
                bound = self.repo.bind_member(pending, uid, self.clock.now())
                if bound is not None:
                    self.repo.set_member_state(uid, MembershipState.ACTIVE, self.clock.now())
                    existing = self.repo.get_member(uid)

        if existing and existing.display_name and existing.display_name != display:
            self.repo.add_name_variant(uid, existing.display_name)

        # Состояние новой записи: суперадмин — сразу ACTIVE, посторонний —
        # PENDING (нужен допуск). upsert не перетирает state существующей записи.
        if existing is not None:
            member = Member(
                tg_user_id=uid,
                display_name=display,
                username=username,
                name_variants=existing.name_variants,
                is_group_member=existing.is_group_member,
                can_dm=existing.can_dm,
                registered_at=existing.registered_at,
                membership_state=existing.membership_state,
            )
        else:
            # строгий режим: посторонний — PENDING до допуска суперадмином.
            # Открытого режима (регистрация = доступ) больше нет: даже без
            # настроенного суперадмина новый участник остаётся PENDING.
            initial = (
                MembershipState.ACTIVE
                if self._is_admin(uid)
                else MembershipState.PENDING
            )
            member = Member(
                tg_user_id=uid,
                display_name=display,
                username=username,
                name_variants=[],
                is_group_member=True,
                can_dm=True,
                membership_state=initial,
            )
        self.repo.upsert_member(member, self.clock.now())

        fresh = self.repo.get_member(uid)
        state = fresh.membership_state if fresh else MembershipState.PENDING

        # суперадмин всегда сохраняет управление, даже при ошибочной конфигурации
        if self._is_admin(uid) and state is not MembershipState.ACTIVE and fresh is not None:
            self.repo.set_member_state(uid, MembershipState.ACTIVE, self.clock.now())
            state = MembershipState.ACTIVE

        if state is MembershipState.ARCHIVED:
            screen = scr.archived_screen()
            self.repo.set_ui_state(uid, chat_id, None, {"s": "archived"})
            return screen, False
        if state is MembershipState.PENDING and self._gate_enabled():
            screen = scr.pending_screen()
            self.repo.set_ui_state(uid, chat_id, None, {"s": "pending"})
            return screen, False
        if not self.is_admitted(uid):
            screen = scr.pending_screen()
            self.repo.set_ui_state(uid, chat_id, None, {"s": "pending"})
            return screen, False

        # ACTIVE: очередь экранов; НОВЫЙ пользователь — welcome (первый контакт:
        # «Ты зарегистрирован», test_h2_start_single_message), существующий —
        # по приоритетам §22.3 (вопрос → UI-02 → главная)
        st = self.repo.get_ui_state(uid).get("screen") or {}
        if existing is None:
            screen = scr.welcome_screen(display, True)
            self.repo.set_ui_state(uid, chat_id, None, {"s": "welcome"})
            return screen, False
        resume = self.build_resume_screen(uid)
        queue = self.user_queue(uid)
        if resume is not None:
            if queue and st.get("s") not in _INPUT_STATES:
                # приоритет 2/4: показываем вопрос (state запишет _render_q-подобная логика)
                first_open = next((q for q in queue if q.status == Status.NO_ANSWER), None)
                if first_open is not None:
                    _, state_d = self._render_q(first_open, viewer=uid)
                    self.repo.set_ui_state(uid, chat_id, None, state_d)
                    return self._render_q(first_open, viewer=uid)[0], True
                if all(q.status != Status.NO_ANSWER for q in queue):
                    _, state_d = self._list(uid)
                    self.repo.set_ui_state(uid, chat_id, None, state_d)
                    return self._list(uid)[0], True
            if st.get("s") in _INPUT_STATES:
                # незавершённый ввод не теряем: возвращаем его экран
                self.repo.set_ui_state(uid, chat_id, None, st)
                return resume, True
            # вопросов нет: главная
            _, state_d = self._main(uid)
            self.repo.set_ui_state(uid, chat_id, None, state_d)
            return resume, True
        screen = scr.welcome_screen(display, False)
        self.repo.set_ui_state(uid, chat_id, None, {"s": "welcome"})
        return screen, False


    # ==== callback (K-инварианты) ====
    async def handle_callback(
        self,
        user_id: int,
        chat_id: int,
        message_id: int,
        data: str,
        callback_query_id: str | None = None,
    ) -> CBResult:
        res = CBResult(screen=None)
        self._dm_screens = []  # очередь личных экранов только на этот callback
        screen: Screen | None
        state: dict = {"s": "main"}
        alert: str | None = None
        dm: list[tuple[int, str]] = []

        # P0-авторизация: рабочие кнопки доступны только допущенным. Посторонний
        # (в т.ч. с валидным форматом callback) не получает ни данных, ни мутаций:
        # ему показывается его текущий экран (ожидание допуска/архив).
        if not self.is_admitted(user_id):
            try:
                parsed_early = decode_cb(data)
            except CallbackParseError:
                parsed_early = {}
            m_early = self.repo.get_member(user_id)
            blocked = (
                scr.archived_screen()
                if m_early is not None
                and m_early.membership_state is MembershipState.ARCHIVED
                else scr.pending_screen()
            )
            res.alert = (
                "Нет прав администратора" if "admin" in parsed_early else "Нет доступа"
            )
            res.screen = blocked
            await self._apply_screen(
                user_id, chat_id, blocked, {"s": "pending"}, main_message_id=message_id
            )
            await self._answer_cq(callback_query_id, res.alert)
            return res

        # K01/K02: callback принимается только от АКТУАЛЬНОГО сообщения.
        # Исключения — rf (перерисовка) и навигация по экранам без мутаций.
        if message_id is not None and not self.is_actual_message(user_id, message_id):
            cur_screen, cur_state = self._rf(user_id)
            res.screen = cur_screen
            res.alert = "⏳ Эти кнопки устарели"
            await self._apply_screen(user_id, chat_id, cur_screen, cur_state, main_message_id=None)
            await self._answer_cq(callback_query_id, res.alert)
            return res

        try:
            parsed = decode_cb(data)
        except CallbackParseError:
            parsed = {}
            screen, state = self._main(user_id)
            alert = "Не понял кнопку"

        if "screen" in parsed:
            key = parsed["screen"]
            if key == "mn":
                screen, state = self._main(user_id)
            elif key == "qs":
                screen, state = self._list(user_id, int(parsed.get("page", 0) or 0))
            elif key == "hp":
                screen, state = self._help(user_id)
            elif key == "nme":
                screen, state = self._name(user_id)
            elif key == "enme":
                screen, state = self._name_edit(user_id)
            else:  # rf: перерисовать текущий экран (совместимость)
                screen, state = self._rf(user_id)
        elif "admin" in parsed:
            screen, state, alert = await self._admin_callback(user_id, parsed)
        elif "request" in parsed:
            result = await self._request_callback(user_id, chat_id, parsed)
            res.dm = result.dm
            res.restore = result.restore
            screen, state, alert = result.screen_state_alert
        elif parsed:
            screen, state, alert, dm = await self._q_callback(user_id, parsed)
        else:
            screen = None

        # K01/K02: callback только от актуального сообщения
        if screen is not None:
            await self._apply_screen(user_id, chat_id, screen, state, main_message_id=message_id)

        res.screen = screen
        res.alert = alert
        res.dm = dm
        res.dm_screens = self._dm_screens  # K12: новые экраны другим пользователям

        await self._answer_cq(callback_query_id, res.alert)
        return res

    def _rf(self, user_id: int) -> tuple[Screen, dict]:
        """Перерисовать текущий экран (callback rf; кнопки «Обновить» в v2 нет)."""
        st = self.repo.get_ui_state(user_id).get("screen") or {}
        s = st.get("s")
        if s in ("q", "cm", "fw") and st.get("qid") is not None:
            qid = int(st["qid"])
            if s == "cm":
                got = self._comment_prompt(qid)
                if got:
                    return got
            if s == "fw":
                scr2, state, _ = self._members(user_id, qid, int(st.get("page", 0)))
                return scr2, state
            got = self._question(user_id, qid)
            if got:
                return got
        if s == "qs":
            return self._list(user_id, int(st.get("page", 0) or 0))
        if s == "hp":
            return self._help(user_id)
        if s in ("nme", "name"):
            return self._name(user_id)
        if s == "admin":
            return self._admin_page(user_id, int(st.get("page", 0) or 0))[:2]
        if s == "pending_list":
            return self._pending_page(user_id, int(st.get("page", 0) or 0))[:2]
        if s == "archive":
            return self._archive_page(user_id, int(st.get("page", 0) or 0))[:2]
        return self._main(user_id)

    # ==== ответ на callback_query (дедуп по id; истёкший — не сбой) ====
    async def _answer_cq(self, cq_id: str | None, text: str | None) -> None:
        if not cq_id or cq_id in self.answered_cqs:
            return
        self.answered_cqs.add(cq_id)
        try:
            await self.ui.answer_callback_query(cq_id, text)
        except Exception as exc:
            from ..tg.api import is_expired_callback_error

            if is_expired_callback_error(exc):
                log.info("callback %s истёк, ответ не доставлен: %s", cq_id, exc)
            else:
                log.warning("answer_callback_query не удался: %s", exc)

    # ==== админ-действия (§23–27) ====
    async def _admin_callback(self, user_id: int, parsed: dict) -> tuple[Screen, dict, str | None]:
        act = parsed["admin"]
        arg = parsed.get("arg")

        if not self._is_admin(user_id):
            # M16/M17: полномочия проверяются на сервере, не скрытой кнопкой
            return self._main(user_id) + ("Нет прав администратора",)

        actor = self.repo.get_member(user_id)
        if actor is not None and actor.membership_state is MembershipState.ARCHIVED:
            return self._main(user_id) + ("⏳ Эти кнопки устарели",)

        if act == "m":  # am: открыть админку
            return self._admin_page(user_id, 0)
        if act == "p":  # ap:<page> / apage: страница списка
            return self._admin_page(user_id, int(arg or 0))
        if act == "c":  # карточка
            m = self.repo.get_member(int(arg or 0))
            if m is None:
                return self._admin_page(user_id, 0)
            return scr.member_card_screen(m), {"s": "card", "uid": m.tg_user_id}, None
        if act == "x":  # архивировать немедленно
            return await self._admin_archive(user_id, int(arg or 0))
        if act == "r":  # восстановить
            target = int(arg or 0)
            saved = await restore_member(self.repo, self.clock, target, admin_id=user_id)
            alert = "♻️ Восстановлен" if saved else "Не получилось восстановить"
            scr2, state, _ = self._archive_page(user_id, 0)
            return scr2, state, alert
        if act == "d":  # экран добавления
            return scr.add_member_screen(), {"s": "add_member"}, None
        if act == "w":  # список ожидающих допуска
            return self._pending_page(user_id, int(arg or 0))
        if act == "y":  # допустить участника (PENDING -> ACTIVE)
            return await self._admin_admit(user_id, int(arg or 0))
        if act == "t":  # отклонить PENDING (ARCHIVED с записью решения)
            return await self._admin_reject(user_id, int(arg or 0))
        if act == "l":  # архив
            return self._archive_page(user_id, 0)
        if act == "g":  # страница архива
            return self._archive_page(user_id, int(arg or 0))
        if act == "b":  # назад из карточки/добавления/архива
            return self._admin_page(user_id, 0)
        return self._admin_page(user_id, 0)

    async def _run_roster(self, fn, user_id: int) -> bool:
        """roster-функции — обычные async: честный await без блокировки event loop."""
        return await fn(self.repo, self.clock, user_id)

    async def _admin_admit(self, user_id: int, target: int) -> tuple[Screen, dict, str | None]:
        """Допуск участника: PENDING -> ACTIVE (единственный путь к рабочим функциям).

        Допускать можно только зарегистрировавшихся (реальный Telegram id);
        суперадмин и уже активный участник повторно не «допускаются» — это
        защита от искусственного расширения доступа (M-контракт).
        """
        if target == user_id or target == self.admin_id:
            return self._pending_page(user_id, 0)[0:2] + ("Администратор уже имеет доступ",)
        member = self.repo.get_member(target)
        if member is None or member.tg_user_id < 0:
            return self._pending_page(user_id, 0)[0:2] + ("Участник ещё не зарегистрировался",)
        if member.membership_state is MembershipState.ARCHIVED:
            return self._pending_page(user_id, 0)[0:2] + (
                "Запись в архиве: сначала восстановите",
            )
        if member.membership_state is not MembershipState.PENDING:
            return self._pending_page(user_id, 0)[0:2] + ("Этот участник уже активен",)
        ok = await self._run_roster(admit_member, target)
        alert = "✅ Допуск выдан" if ok else "Не получилось допустить"
        screen, state, _ = self._pending_page(user_id, 0)
        return screen, state, alert

    def _admin_page(self, user_id: int, page: int) -> tuple[Screen, dict, str | None]:
        members = list_for_admin(self.repo)
        active_count = len(members)
        pending = list_pending_registered(self.repo)
        summary = f"Активных: {active_count}" + (f" · Ожидают: {len(pending)}" if pending else "")
        screen = scr.admin_screen(members, page, summary, pending_count=len(pending))
        return screen, {"s": "admin", "page": page}, None

    async def _admin_reject(self, user_id: int, target: int) -> tuple[Screen, dict, str | None]:
        """Отклонить PENDING-заявку: архивировать, но помнить решение.

        Повторное нажатие идемпотентно; ACTIVE не отклоняется; восстановление
        возвращает такую запись в PENDING, а не в ACTIVE.
        """

        if target == user_id or target == self.admin_id:
            return self._pending_page(user_id, 0)[0:2] + ("Нельзя отклонить администратора",)
        result = self.repo.reject_pending_member(target, user_id, self.clock.now())
        alerts = {
            "rejected": "🗑 Заявка удалена",
            "already_rejected": "Заявка уже удалена",
            "active": "Участник уже активен — не отклонён",
            "invalid": "Нельзя отклонить эту запись",
            "missing": "Заявка не найдена",
            "not_pending": "Заявка уже не ожидает",
        }
        screen, state, _ = self._pending_page(user_id, 0)
        return screen, state, alerts.get(result, "Доступ не выдан")

    def _pending_page(self, user_id: int, page: int) -> tuple[Screen, dict, str | None]:
        """UI-13b: список зарегистрировавшихся и ожидающих допуска (PENDING)."""
        members = list_pending_registered(self.repo)
        screen = scr.pending_list_screen(members, page)
        return screen, {"s": "pending_list", "page": page}, None

    def _archive_page(self, user_id: int, page: int) -> tuple[Screen, dict, str | None]:
        members = list_archived(self.repo)
        screen = scr.archive_screen(members, page)
        return screen, {"s": "archive", "page": page}, None

    async def _admin_archive(self, user_id: int, target: int) -> tuple[Screen, dict, str | None]:
        if target == self.admin_id:
            return (
                self._admin_page(user_id, 0)[0],
                {"s": "admin", "page": 0},
                "Нельзя архивировать администратора",
            )
        member = self.repo.get_member(target)
        if member is None or member.tg_user_id < 0:
            return self._admin_page(user_id, 0) + ("Синтетическую запись архивировать нельзя",)
        saved = await self._run_roster(archive_member, target)
        alert = "🗑️ В архиве" if saved else "Не получилось архивировать"
        scr2, state, _ = self._admin_page(user_id, 0)
        return scr2, state, alert

    # ==== запросы распознавания (UI-17) ====
    async def _request_callback(self, user_id: int, chat_id: int, parsed: dict) -> CBResult:
        rid = parsed["request"]
        act = parsed["action"]
        arg = parsed.get("arg")
        res = CBResult(screen=None)

        def done(screen: Screen, state: dict, alert: str | None) -> CBResult:
            res.screen_state_alert = (screen, state, alert)
            return res

        sess = self._session_ok()
        if sess is None:
            return done(scr.collection_closed_screen(), {"s": "closed"}, "⏳ Время вышло")

        req = self.repo.get_name_request(rid)
        if (
            req is None
            or req.session_id != sess.id
            or not any(r["user_id"] == user_id for r in self.repo.list_recipients(rid))
        ):
            # чужой/закрытый запрос: показать обычный экран
            scr2, state = self._after_question_resolved(user_id)
            return done(scr2, state, "⏳ Эти кнопки устарели")

        if act == "pg":  # страница
            scr2, state = self._whois_screen(req, int(arg or 0))
            return done(scr2, state, None)

        if act == "pk":
            out = await resolve_request(
                self.repo,
                self.clock,
                sess.id,
                rid,
                "known",
                answer_user_id=user_id,
                choice_user_id=int(arg or 0),
            )
            if out["status"] != "resolved":
                # проигравший гонку: показать обычный экран
                scr2, state = self._after_question_resolved(user_id)
                return done(scr2, state, "Запрос уже закрыт")
            # остальные waiting-получатели: восстановить их обычные экраны
            res.restore = self._restores_for_closed_request(rid, except_user=user_id)
            alert = f"✅ Это {out['member'].display_name}"
            scr2, state = self._after_question_resolved(user_id)
            return done(scr2, state, alert)

        if act == "nk":
            out = await resolve_request(
                self.repo, self.clock, sess.id, rid, "unknown", answer_user_id=user_id
            )
            if out["status"] != "unknown":
                scr2, state = self._after_question_resolved(user_id)
                return done(scr2, state, "Запрос уже закрыт")
            res.restore = self._restores_for_closed_request(rid, except_user=user_id)
            scr2, state = self._after_question_resolved(user_id)
            return done(scr2, state, "Записал: имя остаётся неразрешённым")

        if act == "nn" or act == "na":
            out = await resolve_request(
                self.repo, self.clock, sess.id, rid, "nobody", answer_user_id=user_id
            )
            if out["status"] != "wait_username":
                scr2, state = self._after_question_resolved(user_id)
                return done(scr2, state, "Запрос уже закрыт")
            res.restore = self._restores_for_closed_request(rid, except_user=user_id)
            return done(scr.whois_username_screen(rid), {"s": "wusr", "rid": rid}, None)

        if act == "hd":  # отмена ввода username: экран спрятать, запрос в USERNAME
            scr2, state = self._after_question_resolved(user_id)
            return done(scr2, state, None)

        scr2, state = self._after_question_resolved(user_id)
        return done(scr2, state, "Не понял кнопку")

    def _restores_for_closed_request(self, rid: int, except_user: int) -> list[tuple[int, Screen]]:
        """Восстановленные экраны прочих waiting-получателей (§29.4)."""
        out: list[tuple[int, Screen]] = []
        for r in self.repo.list_recipients(rid):
            uid = r["user_id"]
            if uid == except_user or r["state"] == "closed":
                continue
            if self.repo.get_member(uid) is None:
                continue
            scr2 = self.build_resume_screen(uid)
            if scr2 is not None:
                out.append((uid, scr2))
        return out

    # ==== действия над вопросом ====
    async def _q_callback(
        self, user_id: int, parsed: dict
    ) -> tuple[Screen, dict, str | None, list]:
        qid: int = parsed["qid"]
        ver: int = parsed["ver"]
        action: str = parsed["action"]
        arg = parsed.get("arg")

        sess = self._session_ok()
        if sess is None:
            return scr.collection_closed_screen(), {"s": "closed"}, "⏳ Время вышло", []

        q = self.repo.get_question(qid)
        if q is None or q.session_id != sess.id:
            got = self._main(user_id)
            return got[0], got[1], "⏳ Вопрос не найден", []

        # K10/M12 (§27): ARCHIVED-участник исключён из опроса — его кнопки
        # сразу неактуальны, мутаций нет.
        actor = self.repo.get_member(user_id)
        if actor is not None and actor.membership_state is MembershipState.ARCHIVED:
            got = self._main(user_id)
            return got[0], got[1], "⏳ Эти кнопки устарели", []

        # навигация/чтение без мутаций — версия/адресат не проверяются
        if action == "op":
            got = self._question(user_id, qid)
            if got is None:
                got = self._main(user_id)
            return got[0], got[1], None, []

        if action == "cm":
            got = self._comment_prompt(qid)
            if got is None:
                got = self._main(user_id)
            return got[0], got[1], None, []

        if action == "er":
            screen = scr.error_menu_screen(q)
            return screen, {"s": "er", "qid": qid, "ver": ver}, None, []

        if q.assignee_id != user_id:
            scr2, state = self._render_q(q, viewer=user_id)
            return scr2, state, "Этот вопрос сейчас не у тебя", []

        if ver != q.version:
            scr2, state = self._render_q(q, viewer=user_id)
            return scr2, state, "⏳ Устарело", []

        if action == "st":
            st_code = arg or ""
            if st_code not in _STATUS_BY_CODE:
                scr2, state = self._render_q(q, viewer=user_id)
                return scr2, state, "Не понял кнопку", []
            # UI-04: черновик комментария + статус сохраняются атомарно
            st_state = self.repo.get_ui_state(user_id).get("screen") or {}
            if st_state.get("s") == "cmst" and int(st_state.get("qid") or 0) == qid:
                draft = st_state.get("draft") or ""
                self.repo.update_question(
                    qid,
                    status=_STATUS_BY_CODE[st_code],
                    comment=draft,
                    answered_at=self.clock.now(),
                )
                self.repo.set_ui_state(
                    user_id, self.repo.get_ui_state(user_id)["chat_id"], None, {"s": "qs"}
                )
                # B-пакет (§22): отложенный на время ввода вопрос показывается
                # первым — до UI-02 «Мои вопросы»
                scr2, state = self._pending_delivery_screen(user_id) or self._list(user_id)
                return scr2, state, None, []
            self.repo.update_question(
                qid, status=_STATUS_BY_CODE[st_code], answered_at=self.clock.now()
            )
            scr2, state = self._after_question_resolved(user_id)
            return scr2, state, None, []

        if action == "nt":  # открыть UI-07
            screen = scr.not_task_screen(q)
            return screen, {"s": "nt", "qid": qid, "ver": ver}, None, []

        if action == "nc":  # UI-07: выбор категории переклассификации
            cat = Category.DECISION if (arg or "") == "r" else Category.DISCUSSION
            fields = scr.nc_to_fields(cat)
            self.repo.update_question(qid, **fields)
            scr2, state = self._after_question_resolved(user_id)
            return scr2, state, "Помечено: не задача", []

        if action == "fw":
            page = int(arg) if arg and arg.lstrip("-").isdigit() else 0
            scr2, state, alert = self._members(user_id, qid, page)
            return scr2, state, alert, []

        if action == "to":
            return await self._forward(user_id, q, arg)

        if action in ("nx", "pv"):
            queue = self.user_queue(user_id)
            if q not in queue:
                scr2, state = self._render_q(q, viewer=user_id)
                return scr2, state, None, []
            i = queue.index(q)
            j = i + 1 if action == "nx" else i - 1
            if j < 0:
                scr2, state = self._render_q(q, viewer=user_id)
                return scr2, state, "Это первый вопрос", []
            if j >= len(queue):
                scr2, state = self._render_q(q, viewer=user_id)
                return scr2, state, "Дальше вопросов нет", []
            scr2, state = self._render_q(queue[j], viewer=user_id)
            return scr2, state, None, []

        scr2, state = self._render_q(q, viewer=user_id)
        return scr2, state, "Не понял кнопку", []

    async def _forward(
        self, user_id: int, q: Question, arg: str | None, chat_id_hint: int | None = None
    ) -> tuple[Screen, dict, str | None, list]:
        try:
            new_uid = int(arg or "")
        except ValueError:
            scr2, state = self._render_q(q, viewer=user_id)
            return scr2, state, "Не понял кнопку", []
        target = self.repo.get_member(new_uid) if new_uid != q.assignee_id else None
        if target is None or target.membership_state is not MembershipState.ACTIVE:
            scr2, state = self._render_q(q, viewer=user_id)
            return scr2, state, "Не получилось передать", []

        # архив прежнего состояния в llm_notes + ForwardEvent
        was = f"было «{q.status.title}»"
        if q.comment:
            was += f", комментарий «{q.comment}»"
        arch = f"Передано {target.display_name}: {was}"
        if q.llm_notes:
            arch = f"{q.llm_notes} | {arch}"
        hist = [
            *q.forward_history,
            ForwardEvent(user_id, new_uid, target.display_name, self.clock.now()),
        ]
        self.repo.update_question(
            qid=q.id,
            forward_history=hist,
            status=Status.NO_ANSWER,
            assignee_id=new_uid,
            assignee_name=target.display_name,
            comment=None,
            llm_notes=arch,
        )

        dm: list[tuple[int, str]] = []
        # новому: экран вопроса (K12/U17). Доставка — edit актуального
        # сообщения адресата (единая клавиатура, B-пакет), делает её зона app
        # (_deliver_dm_screens). Отдельное сообщение с мёртвыми кнопками
        # больше не создаётся.
        new_state = self.repo.get_ui_state(new_uid).get("screen") or {}
        if new_state.get("s") in ("cm", "cmst", "wusr", "er", "fw"):
            # незавершённый ввод не прерываем (§15, K12): текстовое уведомление,
            # вопрос появится в очереди «Мои вопросы» и после ввода
            dm.append(
                (
                    new_uid,
                    f"📥 Тебе передали вопрос {q.local_no}: {scr.title_of(q)}. Открой 📋 Мои вопросы",
                )
            )
        else:
            # dm_screens: экран вопроса отправляется app'ом в ЕДИНСТВЕННОЕ
            # актуальное сообщение адресата (edit по ui_state, а не новое
            # сообщение с неактуальными кнопками). Прежний message_id
            # СОХРАНЯЕМ: app редактирует по нему; None только если
            # актуального сообщения ещё нет.
            got = self._question(new_uid, q.id)
            if got is not None:
                self._dm_screens.append((new_uid, got[0]))
                prev_mid = self.repo.get_ui_state(new_uid).get("message_id")
                self.repo.set_ui_state(new_uid, new_uid, prev_mid, got[1])

        queue = self.user_queue(user_id)  # переданный вопрос уже не в очереди
        alert = "✅ Вопрос передан"
        if queue and all(x.status != Status.NO_ANSWER for x in queue):
            scr2, state = self._list(user_id)
        elif queue:
            first_open = next(x for x in queue if x.status == Status.NO_ANSWER)
            scr2, state = self._render_q(first_open, viewer=user_id)
        else:
            scr2, state = self._list(user_id)
        return scr2, state, alert, dm

    # ==== текстовый ввод ====
    async def handle_text(
        self, user_id: int, chat_id: int, text: str, message_id: int | None = None
    ) -> TextResult:
        st = self.repo.get_ui_state(user_id).get("screen") or {}
        s = st.get("s")
        # P0-авторизация: текстовый ввод принимается только от допущенных.
        if not self.is_admitted(user_id):
            return TextResult(consumed=False)
        # ARCHIVED: все действия недоступны (§27), текст не потребляем
        actor = self.repo.get_member(user_id)
        if actor is not None and actor.membership_state is MembershipState.ARCHIVED:
            return TextResult(consumed=False)
        if s == "cm":
            return await self._text_comment(user_id, chat_id, text, message_id, st.get("qid"))
        if s == "cmst":
            return await self._text_cmst(user_id, chat_id, text, message_id, st)
        if s in ("name", "enme"):
            return await self._text_name(user_id, chat_id, text, message_id)
        if s == "add_member":
            return await self._text_add_member(user_id, chat_id, text, message_id)
        if s == "wusr":
            return await self._text_wusr(user_id, chat_id, text, message_id, st.get("rid"))
        return TextResult(consumed=False)

    async def _text_comment(
        self, user_id: int, chat_id: int, text: str, message_id: int | None, qid: int | None
    ) -> TextResult:
        q = self.repo.get_question(qid) if qid is not None else None
        if q is None:
            screen, state = self._main(user_id)
            deleted = await self._apply_screen(user_id, chat_id, screen, state)
            return TextResult(screen=screen, delete=deleted)
        if not text.strip():  # пустой — отмена
            got = self._question(user_id, q.id)
            if got is None:
                got = self._main(user_id)
            deleted = await self._apply_screen(
                user_id, chat_id, got[0], got[1], user_message_id=message_id
            )
            return TextResult(screen=got[0], delete=deleted)
        if q.assignee_id != user_id:
            got = self._question(user_id, q.id)
            if got is None:
                got = self._main(user_id)
            return TextResult(screen=got[0], keep_user_message=True)
        try:
            self.repo.update_question(q.id, comment=text.strip())
        except Exception:
            prompt = replace(
                scr.comment_prompt_screen(q),
                alert="Не получилось сохранить, попробуй ещё раз",
            )
            return TextResult(screen=prompt, keep_user_message=True)
        # статус уже выбран -> UI-02; нет -> UI-04 (черновик)
        if q.status == Status.NO_ANSWER:
            draft_state = {"s": "cmst", "qid": q.id, "draft": text.strip()}
            screen = scr.comment_status_screen(q, text.strip())
            deleted = await self._apply_screen(
                user_id, chat_id, screen, draft_state, user_message_id=message_id
            )
            return TextResult(screen=screen, delete=deleted)
        got = self._list(user_id)
        deleted = await self._apply_screen(
            user_id, chat_id, got[0], got[1], user_message_id=message_id
        )
        return TextResult(screen=got[0], delete=deleted)

    async def _text_cmst(self, user_id, chat_id, text, message_id, st: dict) -> TextResult:
        """Текст в режиме cmst не ожидается: статус выбирается кнопкой."""
        qid = st.get("qid")
        got = self._comment_status(user_id, qid, st.get("draft") or "") if qid else None
        if got is None:
            got = self._main(user_id)
        return TextResult(screen=got[0], keep_user_message=True)

    def _comment_status(self, user_id: int, qid: int, draft: str):
        q = self.repo.get_question(qid)
        if q is None:
            return None
        return scr.comment_status_screen(q, draft), {"s": "cmst", "qid": qid, "draft": draft}

    async def _text_name(
        self, user_id: int, chat_id: int, text: str, message_id: int | None
    ) -> TextResult:
        name = text.strip()
        if not name:
            got = self._name_edit(user_id)
            await self._apply_screen(user_id, chat_id, got[0], got[1])
            return TextResult(screen=got[0], keep_user_message=True)
        m = self.repo.get_member(user_id)
        old = m.display_name if m else ""
        from ..domain import Member as _Member

        member = _Member(
            tg_user_id=user_id,
            display_name=name,
            username=m.username if m else None,
            name_variants=m.name_variants if m else [],
            is_group_member=bool(m.is_group_member) if m else True,
            can_dm=bool(m.can_dm) if m else False,
            membership_state=m.membership_state if m else MembershipState.ACTIVE,
        )
        self.repo.upsert_member(member, self.clock.now())
        if old and old != name:
            self.repo.add_name_variant(user_id, old)
        got = self._name(user_id)
        screen = replace(got[0], alert="✏️ Имя записал")
        deleted = await self._apply_screen(
            user_id, chat_id, screen, got[1], user_message_id=message_id
        )
        return TextResult(screen=screen, delete=deleted)

    async def _text_add_member(
        self, user_id: int, chat_id: int, text: str, message_id: int | None
    ) -> TextResult:
        member, code = await add_member_by_username(
            self.repo, getattr(self, "settings", None), self.clock, text
        )
        page_scr, state, _ = self._admin_page(user_id, 0)
        if code == "created":
            screen = replace(page_scr, alert=f"✅ Добавлен @{member.username} (ожидает /start)")
            deleted = await self._apply_screen(
                user_id, chat_id, screen, state, user_message_id=message_id
            )
            return TextResult(screen=screen, delete=deleted)
        if code == "exists":
            screen = replace(page_scr, alert="Уже в списке")
            deleted = await self._apply_screen(
                user_id, chat_id, screen, state, user_message_id=message_id
            )
            return TextResult(screen=screen, delete=deleted)
        # bad_format: остаться в режиме ввода
        prompt = replace(scr.add_member_screen(), alert="Некорректный username")
        deleted = await self._apply_screen(user_id, chat_id, prompt, {"s": "add_member"})
        return TextResult(screen=prompt, keep_user_message=True)

    async def _text_wusr(
        self, user_id: int, chat_id: int, text: str, message_id: int | None, rid
    ) -> TextResult:
        sess = self._session_ok()
        if sess is None or rid is None:
            got = self._main(user_id)
            deleted = await self._apply_screen(user_id, chat_id, got[0], got[1])
            return TextResult(screen=got[0], delete=deleted)
        out = await resolve_request(
            self.repo, self.clock, sess.id, int(rid), "username", username_input=text
        )
        if out["status"] == "bad_username":
            prompt = replace(scr.whois_username_screen(int(rid)), alert="Некорректный username")
            await self._apply_screen(user_id, chat_id, prompt, {"s": "wusr", "rid": rid})
            return TextResult(screen=prompt, keep_user_message=True)
        if out["status"] == "username_saved":
            got = self._after_question_resolved(user_id)
            screen = replace(got[0], alert="Записал")
            deleted = await self._apply_screen(
                user_id, chat_id, screen, got[1], user_message_id=message_id
            )
            return TextResult(screen=screen, delete=deleted)
        got = self._after_question_resolved(user_id)
        deleted = await self._apply_screen(
            user_id, chat_id, got[0], got[1], user_message_id=message_id
        )
        return TextResult(screen=got[0], delete=deleted)

    # ==== применение экрана через порт ====
    async def _send(self, chat_id: int, screen: Screen) -> dict:
        return await self.ui.send_message(chat_id, screen.text, keyboard_of(screen))

    async def _apply_screen(
        self,
        user_id: int,
        chat_id: int,
        screen: Screen,
        state: dict,
        main_message_id: int | None = None,
        user_message_id: int | None = None,
    ) -> list[tuple[int, int]]:
        """Показать экран в основном сообщении (edit, при сбое — новое), удалить ввод.

        main_message_id — сообщение из callback (приоритет над сохранённым).
        K03: при сбое edit отправляем новое сообщение, сохраняем ID атомарно
        с состоянием, затем пытаемся удалить старое (≤48 ч); если удалить
        нельзя — снимаем клавиатуру старого (ошибки глушим).
        """
        deleted: list[tuple[int, int]] = []
        from ..ui_owner import claim as _claim_ui
        from ..ui_owner import owner as _ui_owner
        ui_st = self.repo.get_ui_state(user_id)
        own = _ui_owner(self.repo, user_id)
        main_mid = main_message_id or (own.get("message_id") if own else None) or ui_st.get("message_id")
        kb = keyboard_of(screen)
        new_mid = main_mid
        if main_mid:
            try:
                await self.ui.edit_message_text(chat_id, main_mid, screen.text, kb)
            except Exception as exc:
                if _is_not_modified(exc):
                    pass  # экран уже показывает этот текст — дубль не нужен
                else:
                    sent = await self._send(chat_id, screen)
                    new_mid = sent["message_id"]
        else:
            sent = await self._send(chat_id, screen)
            new_mid = sent["message_id"]
        # новое экранное сообщение уже актуально: фиксируем ID ДО удаления
        # старого (атомарность — одна SQL-операция upsert)
        self.repo.set_ui_state(user_id, chat_id, new_mid, state)
        if new_mid:
            _claim_ui(self.repo, user_id, new_mid, f"legacy:{state.get('s') or 'main'}")
        # фолбэк на новое сообщение: старое больше не актуально. Порядок:
        # delete; если Telegram не дал удалить (старше 48 ч) — снять клавиатуру
        if main_mid and new_mid != main_mid:
            try:
                await self.ui.delete_message(chat_id, main_mid)
            except Exception:
                with contextlib.suppress(Exception):
                    edit_kb = getattr(self.ui, "edit_message_reply_markup", None)
                    if edit_kb is not None:
                        await edit_kb(chat_id, main_mid, None)
        if user_message_id:
            deleted.append((chat_id, user_message_id))
            with contextlib.suppress(Exception):
                await self.ui.delete_message(chat_id, user_message_id)
        return deleted

    # ==== проверка актуальности callback (K02) ====
    def is_actual_message(self, user_id: int, message_id: int | None) -> bool:
        """Callback должен приходить от актуального UI-сообщения.

        Если актуальное сообщение ещё не записано (message_id=None), любой
        первый callback принимается и его сообщение становится актуальным
        (второй действующей клавиатуры у контроллера нет — K04 не нарушается).
        """
        if message_id is None:
            return True  # вызывающая сторона не передала message (тестовый контур)
        from ..ui_owner import owner as _ui_owner
        own = _ui_owner(self.repo, user_id)
        if own is not None and own.get("message_id"):
            return int(own["message_id"]) == int(message_id)
        # Совместимость legacy до появления канонического владельца.
        st = self.repo.get_ui_state(user_id)
        return st.get("message_id") in (None, message_id)
