"""Машина экранов: /start, callback-кнопки и текстовый ввод.

Правила:
- у пользователя ровно одно основное сообщение с кнопками, оно хранится
  в repo.ui_state (user_id, chat_id, message_id, screen-словарь);
- handle_callback всегда редактирует message_id из callback;
- действия над вопросом проверяют: активная сессия в COLLECTING,
  now < cycle_end, assignee == user, version из callback. Нарушение —
  alert «Устарело», экран перерисовывается актуальным состоянием, без мутаций.
"""

from __future__ import annotations

import contextlib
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
    Question,
    Screen,
    Session,
    SessionState,
    Status,
    decode_cb,
)
from ..llm.base import LLMClient, LLMError, members_to_refs
from ..storage import Repo
from . import screens as scr
from .screens import WEEKDAYS_RU

_STATUS_BY_CODE = {k: v for k, v in STATUS_CODES.items() if isinstance(v, Status)}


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


@dataclass
class TextResult:
    screen: Screen | None = None
    delete: list[tuple[int, int]] = field(default_factory=list)
    keep_user_message: bool = False  # при ошибке сохранения True
    consumed: bool = True  # текст обработан ботом (иначе False — не наш)


def keyboard_of(screen: Screen) -> dict | None:
    """Screen -> Telegram reply_markup (inline_keyboard)."""
    if not screen.keyboard:
        return None
    return {
        "inline_keyboard": [
            [{"text": b.label, "callback_data": b.data} for b in row] for row in screen.keyboard
        ]
    }


class UIController:
    def __init__(
        self,
        repo: Repo,
        clock: Clock,
        llm: LLMClient,
        ui: UIClientPort,
        group_chat_id: int = -1002000,
    ):
        self.repo = repo
        self.clock = clock
        self.llm = llm
        self.ui = ui
        self.group_chat_id = group_chat_id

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
    def _deadline_str(self, sess: Session) -> str:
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

    def _main(self, user_id: int) -> tuple[Screen, dict]:
        m = self.repo.get_member(user_id)
        name = m.display_name if m else "сосед"
        sess = self._session_ok()
        queue = self.user_queue(user_id)
        done = sum(1 for q in queue if q.status != Status.NO_ANSWER)
        stats = {
            "total": len(queue),
            "done": done,
            "open": len(queue) - done,
            "deadline_str": self._deadline_str(sess) if sess else "вторник, 21:30",
        }
        return scr.main_screen(name, stats, sess is not None), {"s": "main"}

    def _list(self, user_id: int) -> tuple[Screen, dict]:
        items = [(q.id, scr.title_of(q), q.status.icon) for q in self.user_queue(user_id)]
        return scr.questions_list_screen(items), {"s": "qs"}

    def _help(self, user_id: int) -> tuple[Screen, dict]:
        m = self.repo.get_member(user_id)
        return scr.help_screen(m.display_name if m else "", m is not None), {"s": "hp"}

    def _name(self, user_id: int) -> tuple[Screen, dict]:
        m = self.repo.get_member(user_id)
        return scr.name_screen(m.display_name if m else ""), {"s": "name"}

    def _question(self, user_id: int, qid: int) -> tuple[Screen, dict]:
        q = self.repo.get_question(qid)
        if q is None:
            return self._main(user_id)
        return self._render_q(q, viewer=user_id)

    def _render_q(self, q: Question, viewer: int | None = None) -> tuple[Screen, dict]:
        queue = self.user_queue(q.assignee_id) if q.assignee_id else self.user_queue(viewer or 0)
        idx = queue.index(q) + 1 if q in queue else 0
        member_name = None
        if q.assignee_id:
            am = self.repo.get_member(q.assignee_id)
            member_name = am.display_name if am else q.assignee_name
        return scr.question_screen(q, idx, len(queue), member_name), {"s": "q", "qid": q.id}

    def _comment_prompt(self, qid: int) -> tuple[Screen, dict]:
        q = self.repo.get_question(qid)
        if q is None:
            return scr.stale_screen(), {"s": "main"}
        return scr.comment_prompt_screen(q), {"s": "cm", "qid": qid}

    def _members(self, user_id: int, qid: int, page: int) -> tuple[Screen, dict, str | None]:
        q = self.repo.get_question(qid)
        if q is None:
            return self._main(user_id)
        members = [m for m in self.repo.list_members() if m.tg_user_id != user_id]
        pages = max(1, -(-len(members) // scr.PER_PAGE))
        alert = None
        if page >= pages:
            alert = "Дальше страниц нет"
        elif page < 0:
            alert = "Это первая страница"
        page = max(0, min(page, pages - 1))
        screen = scr.members_screen(q, members, page)
        return screen, {"s": "fw", "qid": qid, "page": page}, alert

    def _rf(self, user_id: int) -> tuple[Screen, dict]:
        """Перерисовать текущий экран (кнопка 🔄 Обновить)."""
        st = self.repo.get_ui_state(user_id).get("screen") or {}
        s = st.get("s")
        if s in ("q", "cm", "fw") and st.get("qid") is not None:
            qid = st["qid"]
            if s == "cm":
                return self._comment_prompt(qid)
            if s == "fw":
                scr2, state, _ = self._members(user_id, qid, int(st.get("page", 0)))
                return scr2, state
            return self._question(user_id, qid)
        if s == "qs":
            return self._list(user_id)
        if s == "hp":
            return self._help(user_id)
        if s == "name":
            return self._name(user_id)
        return self._main(user_id)

    # ==== /start ====
    async def handle_start(self, tg_user: dict, chat_id: int) -> tuple[Screen, bool]:
        """Регистрация + выбор экрана: опрос, если есть активные вопросы.

        Возвращает (screen, is_main): is_main=True — вместо welcome показываем
        актуальный опрос (у пользователя есть незакрытые задачи в активной
        сессии). Раньше /start всегда рисовал welcome и ЗАТИРАЛ сообщение
        опроса (реальный баг: poll message_id=11 превратился в приветствие).
        """
        uid = int(tg_user["id"])
        first = (tg_user.get("first_name") or "").strip()
        last = (tg_user.get("last_name") or "").strip()
        display = " ".join(x for x in (first, last) if x) or tg_user.get("username") or "Сосед"
        existing = self.repo.get_member(uid)
        if existing and existing.display_name and existing.display_name != display:
            self.repo.add_name_variant(uid, existing.display_name)
        member = Member(
            tg_user_id=uid,
            display_name=display,
            username=tg_user.get("username"),
            name_variants=existing.name_variants if existing else [],
            is_group_member=True,
            can_dm=True,
        )
        self.repo.upsert_member(member, self.clock.now())
        # активные вопросы? -> главный экран с опросом вместо welcome
        queue = self.user_queue(uid)
        if queue:
            screen, state = self._main(uid)
            self.repo.set_ui_state(uid, chat_id, None, state)
            return screen, True
        screen = scr.welcome_screen(display, existing is None)
        # Отправкой занимается вызывающая сторона (app._send_screen); здесь
        # только помечаем ожидание welcome-экрана в ui_state. Раньше метод
        # отправлял сам, и тот же экран уходил ДВАЖДЫ (дубль /start).
        self.repo.set_ui_state(uid, chat_id, None, {"s": "welcome"})
        return screen, False

    # ==== callback ====
    async def handle_callback(
        self,
        user_id: int,
        chat_id: int,
        message_id: int,
        data: str,
        callback_query_id: str | None = None,
    ) -> CBResult:
        res = CBResult(screen=None)
        screen: Screen | None
        state: dict = {"s": "main"}
        alert: str | None = None
        dm: list[tuple[int, str]] = []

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
                screen, state = self._list(user_id)
            elif key == "hp":
                screen, state = self._help(user_id)
            elif key == "nme":
                screen, state = self._name(user_id)
            else:  # rf
                screen, state = self._rf(user_id)
        elif parsed:
            screen, state, alert, dm = await self._q_callback(user_id, parsed)
        else:
            screen = None

        res.screen = screen
        res.alert = alert
        res.dm = dm

        if screen is not None:
            await self._apply_screen(user_id, chat_id, screen, state, main_message_id=message_id)

        if callback_query_id:
            await self.ui.answer_callback_query(callback_query_id, res.alert)
        return res

    async def _q_callback(
        self, user_id: int, parsed: dict
    ) -> tuple[Screen, dict, str | None, list]:
        qid: int = parsed["qid"]
        ver: int = parsed["ver"]
        action: str = parsed["action"]
        arg = parsed.get("arg")

        sess = self._session_ok()
        if sess is None:
            screen, state = self._main(user_id)
            return screen, state, "⏳ Устарело", []

        q = self.repo.get_question(qid)
        if q is None or q.session_id != sess.id:
            screen, state = self._main(user_id)
            return screen, state, "⏳ Вопрос не найден", []

        # навигация без мутаций — проверка версии/адресата не нужна
        if action == "op":
            screen, state = self._question(user_id, qid)
            return screen, state, None, []

        if q.assignee_id != user_id:
            screen, state = self._render_q(q, viewer=user_id)
            return screen, state, "Этот вопрос сейчас не у тебя", []

        if ver != q.version:
            screen, state = self._render_q(q, viewer=user_id)
            return screen, state, "⏳ Устарело", []

        if action == "st":
            st = _STATUS_BY_CODE.get(arg or "")
            if st is None:
                screen, state = self._render_q(q, viewer=user_id)
                return screen, state, "Не понял кнопку", []
            self.repo.update_question(qid, status=st, answered_at=self.clock.now())
            queue = self.user_queue(user_id)
            if queue and all(x.status != Status.NO_ANSWER for x in queue):
                return scr.all_done_screen(), {"s": "done"}, None, []
            q2 = self.repo.get_question(qid)
            screen, state = self._render_q(q2, viewer=user_id)  # type: ignore[arg-type]
            return screen, state, None, []

        if action == "nt":
            refs = members_to_refs(self.repo.list_members())
            notes = None
            try:
                pr = await self.llm.pick_category(q.source_text, refs)
                cat = pr.category
            except LLMError:
                cat = Category.DISCUSSION
                notes = "LLM недоступна"
            if cat == Category.TASK:  # «не задача» не может остаться задачей
                cat = Category.DISCUSSION
            status = Status.NEEDS_DECISION if cat == Category.DECISION else Status.DISCUSSION
            fields: dict = {"not_task": True, "category": cat, "status": status}
            if notes:
                fields["llm_notes"] = notes
            self.repo.update_question(qid, **fields)
            alert = "✋ Отметил как «не задача»"
            queue = self.user_queue(user_id)
            if queue:
                screen, state = self._render_q(queue[0], viewer=user_id)
                return screen, state, alert, []
            return scr.all_done_screen(), {"s": "done"}, alert, []

        if action == "cm":
            screen, state = self._comment_prompt(qid)
            return screen, state, None, []

        if action == "fw":
            page = int(arg) if arg and arg.lstrip("-").isdigit() else 0
            screen, state, alert = self._members(user_id, qid, page)
            return screen, state, alert, []

        if action == "to":
            return await self._forward(user_id, q, arg)

        if action in ("nx", "pv"):
            queue = self.user_queue(user_id)
            if q not in queue:
                screen, state = self._render_q(q, viewer=user_id)
                return screen, state, None, []
            i = queue.index(q)
            j = i + 1 if action == "nx" else i - 1
            if j < 0:
                screen, state = self._render_q(q, viewer=user_id)
                return screen, state, "Это первый вопрос", []
            if j >= len(queue):
                screen, state = self._render_q(q, viewer=user_id)
                return screen, state, "Дальше вопросов нет", []
            screen, state = self._render_q(queue[j], viewer=user_id)
            return screen, state, None, []

        screen, state = self._render_q(q, viewer=user_id)
        return screen, state, "Не понял кнопку", []

    async def _forward(
        self, user_id: int, q: Question, arg: str | None
    ) -> tuple[Screen, dict, str | None, list]:
        try:
            new_uid = int(arg or "")
        except ValueError:
            screen, state = self._render_q(q, viewer=user_id)
            return screen, state, "Не понял кнопку", []
        target = self.repo.get_member(new_uid) if new_uid != user_id else None
        if target is None:
            screen, state = self._render_q(q, viewer=user_id)
            return screen, state, "Не получилось передать", []

        # архив прежнего состояния в строке истории (llm_notes) + ForwardEvent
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
        dm = [
            (
                new_uid,
                f"📥 Тебе передали вопрос {q.local_no}: {scr.title_of(q)}. Открой 📋 Мои вопросы",
            )
        ]

        queue = self.user_queue(user_id)  # переданный вопрос уже не в очереди
        alert = "✅ Вопрос передан"
        if queue:
            screen, state = self._render_q(queue[0], viewer=user_id)
        else:
            screen, state = scr.all_done_screen(), {"s": "done"}
        return screen, state, alert, dm

    # ==== текстовый ввод ====
    async def handle_text(
        self, user_id: int, chat_id: int, text: str, message_id: int | None = None
    ) -> TextResult:
        st = self.repo.get_ui_state(user_id).get("screen") or {}
        s = st.get("s")
        if s == "cm":
            return await self._text_comment(user_id, chat_id, text, message_id, st.get("qid"))
        if s == "name":
            return await self._text_name(user_id, chat_id, text, message_id)
        return TextResult(consumed=False)

    async def _text_comment(
        self, user_id: int, chat_id: int, text: str, message_id: int | None, qid: int | None
    ) -> TextResult:
        q = self.repo.get_question(qid) if qid is not None else None
        if q is None:
            screen, state = self._main(user_id)
            await self._apply_screen(user_id, chat_id, screen, state)
            return TextResult(screen=screen)
        if not text.strip():  # пустой — отмена
            screen, state = self._question(user_id, q.id)
            deleted = await self._apply_screen(
                user_id, chat_id, screen, state, user_message_id=message_id
            )
            return TextResult(screen=screen, delete=deleted)
        if q.assignee_id != user_id:
            screen, state = self._question(user_id, q.id)
            return TextResult(screen=screen, keep_user_message=True)
        try:
            self.repo.update_question(q.id, comment=text.strip())
        except Exception:
            prompt = replace(
                scr.comment_prompt_screen(q), alert="Не получилось сохранить, попробуй ещё раз"
            )
            return TextResult(screen=prompt, keep_user_message=True)
        screen, state = self._question(user_id, q.id)
        deleted = await self._apply_screen(
            user_id, chat_id, screen, state, user_message_id=message_id
        )
        return TextResult(screen=screen, delete=deleted)

    async def _text_name(
        self, user_id: int, chat_id: int, text: str, message_id: int | None
    ) -> TextResult:
        name = text.strip()
        if not name:
            screen, state = self._name(user_id)
            await self._apply_screen(user_id, chat_id, screen, state)
            return TextResult(screen=screen, keep_user_message=True)
        m = self.repo.get_member(user_id)
        old = m.display_name if m else ""
        member = Member(
            tg_user_id=user_id,
            display_name=name,
            username=m.username if m else None,
            name_variants=m.name_variants if m else [],
            is_group_member=bool(m.is_group_member) if m else True,
            can_dm=bool(m.can_dm) if m else False,
        )
        self.repo.upsert_member(member, self.clock.now())
        if old and old != name:
            self.repo.add_name_variant(user_id, old)
        screen = replace(scr.welcome_screen(name, False), alert="✏️ Имя записал")
        deleted = await self._apply_screen(
            user_id, chat_id, screen, {"s": "welcome"}, user_message_id=message_id
        )
        return TextResult(screen=screen, delete=deleted)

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
        """
        deleted: list[tuple[int, int]] = []
        main_mid = main_message_id or self.repo.get_ui_state(user_id).get("message_id")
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
        self.repo.set_ui_state(user_id, chat_id, new_mid, state)
        if user_message_id:
            deleted.append((chat_id, user_message_id))
            with contextlib.suppress(Exception):
                await self.ui.delete_message(chat_id, user_message_id)
        return deleted
