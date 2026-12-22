"""Доменные типы проекта. Контракты, на которых строятся все модули и тесты."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


# ==== Статусы и категории ====
class Status(StrEnum):
    NO_ANSWER = "no_answer"  # ⚪ нет ответа (по умолчанию)
    DONE = "done"  # ✅ сделано
    IN_PROGRESS = "in_progress"  # 🔄 в работе
    UNCHANGED = "unchanged"  # 💤 без изменений
    BLOCKED = "blocked"  # 🧱 застопорилось
    NEEDS_DECISION = "needs_decision"  # 🗳️ нужно решение собрания
    DISCUSSION = "discussion"  # 💬 обсуждение

    @property
    def icon(self) -> str:
        return {
            Status.NO_ANSWER: "⚪",
            Status.DONE: "✅",
            Status.IN_PROGRESS: "🔄",
            Status.UNCHANGED: "💤",
            Status.BLOCKED: "🧱",
            Status.NEEDS_DECISION: "🗳️",
            Status.DISCUSSION: "💬",
        }[self]

    @property
    def title(self) -> str:
        return {
            Status.NO_ANSWER: "Нет ответа",
            Status.DONE: "Сделано",
            Status.IN_PROGRESS: "В работе",
            Status.UNCHANGED: "Без изменений",
            Status.BLOCKED: "Застопорилось",
            Status.NEEDS_DECISION: "Нужно решение собрания",
            Status.DISCUSSION: "Обсуждение",
        }[self]

    @classmethod
    def selectable(cls) -> tuple[Status, ...]:
        """Статусы, доступные участнику через кнопки."""
        return (
            Status.DONE,
            Status.IN_PROGRESS,
            Status.UNCHANGED,
            Status.BLOCKED,
            Status.NEEDS_DECISION,
        )


class Category(StrEnum):
    TASK = "task"  # задача
    DECISION = "decision"  # требует решения собрания
    DISCUSSION = "discussion"  # обсуждение


class SessionState(StrEnum):
    AWAITING_PROTOCOL = "awaiting_protocol"  # ждём/принимаем протокол
    COLLECTING = "collecting"  # вопросы разосланы, собираем ответы
    CLOSED = "closed"  # сессия закрыта, снимок опубликован
    CLOSED_NO_PROTOCOL = "closed_no_protocol"  # дедлайн, протокола не было


class MembershipState(StrEnum):
    """Состояние членства (UX v2 §8.1).

    ACTIVE — одобрен, участвует в распознавании имён и опросах;
    PENDING — добавлен по username, личность не привязана к Telegram ID;
    ARCHIVED — исключён из текущих операций, исторические записи сохранены.
    """

    ACTIVE = "active"
    PENDING = "pending"
    ARCHIVED = "archived"


# ==== Запросы распознавания имён (UX v2, UI-17) ====
class RequestState(StrEnum):
    """Состояние запроса «Кто это?»."""

    OPEN = "open"  # опрос идёт, ответы принимаются
    RESOLVED = "resolved"  # выбран конкретный участник
    USERNAME = "username"  # ожидается/получен username («никого из списка»)
    EXPIRED = "expired"  # дедлайн, никто не ответил


class RecipientState(StrEnum):
    """Состояние конкретного получателя запроса."""

    WAITING = "waiting"  # кнопки активны, ждём ответ
    ANSWERED = "answered"  # этот получатель ответил (первым)
    CLOSED = "closed"  # запрос закрыт, кнопки отозваны


@dataclass
class NameRequest:
    """Запрос распознавания неизвестного имени в рамках сессии."""

    id: int
    session_id: int
    norm_name: str  # нормализованное имя (lower, ё->е)
    raw_name: str  # исходное имя из протокола — дословно
    state: RequestState = RequestState.OPEN
    resolution_user_id: int | None = None  # выбранный участник (или None)
    created_at: datetime | None = None
    resolved_at: datetime | None = None


# ==== Участники ====
@dataclass
class Member:
    tg_user_id: int
    display_name: str
    username: str | None = None
    name_variants: list[str] = field(default_factory=list)
    is_group_member: bool = False
    can_dm: bool = False  # мы хоть раз успешно отправили личное сообщение
    registered_at: datetime | None = None
    updated_at: datetime | None = None
    membership_state: MembershipState = MembershipState.ACTIVE

    def all_names(self) -> list[str]:
        names = [self.display_name]
        if self.username:
            names.append(self.username)
        names.extend(self.name_variants)
        return [n for n in dict.fromkeys(n for n in names if n) if n]


# ==== Исходные сообщения Telegram (типизированное представление) ====
@dataclass
class TextBlock:
    """Один текстовый блок сообщения. Для обычных сообщений блок один."""

    text: str
    kind: str = "text"  # text | paragraph | heading | list_item | quote
    entities_json: str | None = None  # raw entities как JSON-строка (сохраняем формат)


@dataclass
class SourceMessage:
    """Нормализованное исходное сообщение Telegram.

    Хранит текст ИЛИ файловые данные, позицию в топике, сведения о редактировании.
    raw_json содержит исходное (урезанное) сообщение как строку — для отладки и
    защитного разбора полей, которых нет в модели (rich_message и т.п.).
    """

    chat_id: int
    message_id: int
    thread_id: int | None
    user_id: int | None
    user_name: str | None
    is_bot: bool
    date: datetime  # aware UTC
    edited: bool  # пришло через edited_message
    edit_date: datetime | None
    kind: str  # text | document | photo | unknown
    text: str | None  # текст или подпись
    blocks: list[TextBlock] = field(default_factory=list)
    doc_name: str | None = None
    doc_text: str | None = None  # содержимое .txt-документа, если удалось прочитать
    raw_json: str = ""

    def combined_text(self) -> str:
        """Весь текстовый контент сообщения."""
        if self.doc_text:
            return self.doc_text
        if self.blocks:
            return "\n".join(b.text for b in self.blocks)
        return self.text or ""


# ==== Вопросы ====
@dataclass
class ForwardEvent:
    from_user: int | None
    to_user: int | None  # None — адресат не зарегистрирован, храним имя
    to_name: str | None
    at: datetime


@dataclass
class Question:
    id: int
    session_id: int
    local_no: int  # номер для отображения (1..n)
    source_anchor: str  # позиция в исходном документе (напр. "block:5" или "msg:12:para:3")
    source_text: str  # ДОСЛОВНЫЙ исходный фрагмент — изменять запрещено
    category: Category
    status: Status = Status.NO_ANSWER
    assignee_id: int | None = None  # текущий адресат (members.tg_user_id)
    assignee_name: str | None = None  # адресат, не зарегистрированный в боте
    owner_guess: str | None = None  # предположение LLM (имя из текста)
    owner_confidence: float | None = None
    llm_notes: str | None = None  # примечания модели, отделённые от исходного текста
    # Семантические ГИПОТЕЗЫ модели (ТЗ A2). НИКОГДА не являются статусом задачи:
    # статус берётся только из ответов участников (ТЗ D3). Нужны для ручного
    # протокола (D4: исходное состояние показывается отдельно, срок — при наличии).
    reported_state: str | None = None  # new|in_progress|reported_done|deferred|unknown
    decision_state: str | None = None  # open|adopted|rejected|deferred
    due_date: str | None = None  # ISO YYYY-MM-DD или None (только явный срок)
    not_task: bool = False  # отмечен участником как «Это не задача»
    comment: str | None = None
    answered_at: datetime | None = None
    version: int = 1  # растёт при каждом изменении — защита устаревших кнопок
    forward_history: list[ForwardEvent] = field(default_factory=list)
    name_request_id: int | None = None  # запрос распознавания имени (UI-17)
    created_at: datetime | None = None
    # Идентичность источника при повторном анализе (ТЗ C6): id сообщения корпуса
    # и проверенный диапазон цитаты в исходном тексте. Одинаковый текст в разных
    # сообщениях — разные вопросы.
    source_message_id: str | None = None
    quote_start: int | None = None
    quote_end: int | None = None

    def last_addressee(self) -> str:
        """Имя последнего адресата для протокола."""
        if self.forward_history:
            last = self.forward_history[-1]
            if last.to_name:
                return last.to_name
        if self.assignee_id:
            return self.assignee_name or f"id:{self.assignee_id}"
        return self.assignee_name or self.owner_guess or ""


# ==== Сессия (недельный цикл) ====
@dataclass
class Session:
    id: int
    cycle_start: datetime
    cycle_end: datetime
    state: SessionState
    reminder_sent: bool = False
    analysis_done: bool = False
    snapshot_taken: bool = False
    is_test: bool = False
    published_at: datetime | None = None
    closed_at: datetime | None = None
    protocol_message_id: int | None = None
    protocol_chat_id: int | None = None
    llm_mode: str | None = None
    created_at: datetime | None = None


# ==== UI: экраны и callback-данные ====
@dataclass(frozen=True)
class Btn:
    label: str
    data: str


@dataclass(frozen=True)
class Screen:
    """Экран «бота как приложения»: текст + inline-клавиатура. Без Telegram-зависимостей."""

    text: str
    keyboard: tuple[tuple[Btn, ...], ...] = ()
    alert: str | None = None  # всплывающее уведомление callback-кнопки
    edit_mode: str | None = None  # ожидание ввода текста: 'comment' | 'name'
    edit_qid: int | None = None  # к какому вопросу относится ввод


class CallbackParseError(ValueError):
    pass


_CB_SIMPLE = re.compile(r"^(mn|rf|hp|qs|qs\d+|nme|enme)$")
_CB_Q = re.compile(r"^q(\d+):(\d+):([a-z]{2})(?::([-\w]+))?$")
_CB_REQUEST = re.compile(r"^r(\d+):([a-z]{2})(?::?([-\w]+))?$")
_CB_ADMIN = re.compile(r"^a([a-z])(?::?([-\w]+))?$")

STATUS_CODES = {
    "d": Status.DONE,
    "i": Status.IN_PROGRESS,
    "u": Status.UNCHANGED,
    "b": Status.BLOCKED,
    "r": Status.NEEDS_DECISION,
    "w": Status.DISCUSSION,  # «🗣 Нужно обсудить» (контракт уточнит пакет C)
    "nt": "not_task",
}
# Status — StrEnum (isinstance str), поэтому фильтр по isinstance(v, Status),
# а не по "не строка": иначе CODE_OF остаётся пустым.
CODE_OF = {v: k for k, v in STATUS_CODES.items() if isinstance(v, Status)}


def cb_status(status: Status) -> str:
    return CODE_OF[status]


_REQUEST_ACTIONS = {"pk", "nk", "nn", "pg", "hd", "na"}
# меню, страница, карточка, архив, restore, add, список, стр., назад,
# ожидающие (w), допуск (y), отклонение заявки (t)
_ADMIN_ACTIONS = set("mpcxrdlgabwyt")


def decode_cb(data: str) -> dict:
    """Разобрать callback_data. Поддержанные формы:

    mn|rf|hp|qs|qs<page>|nme|enme     — простые экраны (qs<page> -> {"screen":
                                        "qs", "page": int})
    q<qid>:<ver>:<act>[:<arg>]      — действия над вопросом:
        st:<d|i|u|b|r|w> статус
        nt              — «это не задача»
        cm              — режим комментария
        fw:<page>       — список участников для передачи
        to:<user_id>    — передать участнику
        nx | pv         — следующий/предыдущий вопрос
        op              — открыть вопрос (только чтение)
    r<rid>:<act>[:<arg>]            — действия над запросом распознавания:
        pk:<user_id>    — «это <имя>» (выбор известного)
        nk              — «не знаю»
        nn              — «никого из списка»
        pg:<page>       — страница списка кандидатов
        hd              — скрыть экран ввода username (запрос остаётся USERNAME)
    a<act>[:<arg>]                  — админ-действия:
        m               — открыть админку
        p:<page>        — страница списка участников
        c:<uid>         — карточка участника
        x:<uid>         — архивировать
        r:<uid>         — восстановить
        d               — экран добавления
        l               — список архива
        g:<page>        — страница архива
        b               — назад
    """
    m = _CB_SIMPLE.match(data)
    if m:
        key = m.group(1)
        if key.startswith("qs") and len(key) > 2:  # qs<page>, напр. qs2
            return {"screen": "qs", "page": int(key[2:])}
        return {"screen": key}
    m = _CB_Q.match(data)
    if m:
        arg = m.group(4)
        return {
            "qid": int(m.group(1)),
            "ver": int(m.group(2)),
            "action": m.group(3),
            "arg": arg,
        }
    m = _CB_REQUEST.match(data)
    if m:
        # 0.2.2: конечная кнопка компактного WhoIs ведёт в необязательный ввод.
        act = m.group(2)
        if act not in _REQUEST_ACTIONS:
            raise CallbackParseError(f"неизвестное действие запроса: {data!r}")
        return {"request": int(m.group(1)), "action": act, "arg": m.group(3)}
    m = _CB_ADMIN.match(data)
    if m:
        act = m.group(1)
        if act not in _ADMIN_ACTIONS:
            raise CallbackParseError(f"неизвестное админ-действие: {data!r}")
        return {"admin": act, "arg": m.group(2)}
    raise CallbackParseError(f"неизвестный callback_data: {data!r}")


def encode_q(qid: int, ver: int, action: str, arg: str | None = None) -> str:
    base = f"q{qid}:{ver}:{action}"
    if arg is not None:
        base += f":{arg}"
    if len(base) > 64:
        raise ValueError(f"callback_data длиннее 64 байт: {base}")
    return base


def encode_request(rid: int, action: str, arg: str | None = None) -> str:
    """callback_data действия над запросом распознавания: r<rid>:<act>[:<arg>]."""
    base = f"r{rid}:{action}"
    if arg is not None:
        base += f":{arg}"
    if len(base) > 64:
        raise ValueError(f"callback_data длиннее 64 байт: {base}")
    return base


def encode_admin(act: str, arg: str | int | None = None) -> str:
    """callback_data админ-действия: a<act> или a<act>:<arg>.

    Примеры: encode_admin('m') == 'am'; encode_admin('x', 5001) == 'ax:5001'.
    Обе формы ('ax5001' и 'ax:5001') decode_cb разбирает одинаково.
    """
    base = f"a{act}"
    if arg is not None:
        base += f":{arg}"
    if len(base) > 64:
        raise ValueError(f"callback_data длиннее 64 байт: {base}")
    return base


def normalize_username(s: str | None) -> str | None:
    """Нормализация username для поиска: strip, без ведущего @, lower.

    Пустое/None -> None. Для отображения показывать @username как есть.
    """
    if not s:
        return None
    s = s.strip()
    if s.startswith("@"):
        s = s[1:]
    s = s.lower()
    return s or None
