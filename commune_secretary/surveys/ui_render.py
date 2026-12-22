"""Pure UI and navigation for Horsec 0.2.1; no API/DB access.

Integrate with the existing durable callback, authorization and delivery pipeline.
All text returned here uses Telegram HTML parse mode.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import escape
from urllib.parse import urlsplit

STATUS = {"done": "Готово", "in_progress": "В работе", "postponed": "Отложено", "blocked": "Есть препятствие"}
CODES = {"d": "done", "w": "in_progress", "o": "postponed", "b": "blocked"}
_PUBLIC = re.compile(r"[A-Z][A-Z0-9]{0,15}-[0-9]{1,15}\Z", re.ASCII)
_TEAM = re.compile(r"/team/[0-9a-f]{12}/?\Z", re.ASCII)
_TAG = re.compile(r"[a-zA-Z0-9_-]+\Z", re.ASCII)


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def clip(text: str, limit: int) -> str:
    """Limit displayed characters without clipping a surrogate or HTML tag."""
    if units(text) <= limit:
        return text
    if limit <= 0:
        return ""
    data = text.encode("utf-16-le")[: max(0, limit - 1) * 2]
    return data.decode("utf-16-le", errors="ignore") + "…"


def card_url(team_base: str | None, public_id: str | None) -> str | None:
    if not team_base or not public_id or not _PUBLIC.fullmatch(public_id):
        return None
    try:
        p = urlsplit(team_base)
    except ValueError:
        return None
    if (p.scheme != "https" or p.netloc != "ru.yougile.com" or p.query or p.fragment
            or not _TEAM.fullmatch(p.path)):
        return None
    return f"https://ru.yougile.com{p.path.rstrip('/')}/#{public_id}"


@dataclass(frozen=True)
class Task:
    uuid: str
    public_id: str
    title: str
    column: str

    @classmethod
    def from_item(cls, item: Mapping) -> Task:
        return cls(str(item["task_uuid"]), str(item.get("public_id") or ""),
                   str(item.get("title") or "Без названия"),
                   str(item.get("column_title") or "Не указано"))


@dataclass(frozen=True)
class Answer:
    status: str | None = None
    comment: str = ""

    @property
    def answered(self) -> bool:
        return self.status in STATUS

    @classmethod
    def from_row(cls, row: Mapping | None) -> Answer:
        return cls(row.get("status"), str(row.get("comment") or "")) if row else cls()


@dataclass(frozen=True)
class View:
    kind: str  # task, menu, list, comment, help
    index: int | None = None
    revision: bool = False


@dataclass(frozen=True)
class Screen:
    text: str
    reply_markup: dict
    parse_mode: str = "HTML"


def button(label: str, data: str) -> dict:
    if not data or len(data.encode("utf-8")) > 64:
        raise ValueError("Invalid callback_data length")
    return {"text": label, "callback_data": data}


def callback(kind: str, tag: str, index: int, version: int, code: str | None = None) -> str:
    if not _TAG.fullmatch(tag) or index < 0 or version <= 0:
        raise ValueError("Invalid callback scope")
    if kind not in {"s", "c", "o", "m", "l", "h", "r", "x"}:
        raise ValueError("Invalid callback action")
    if (kind == "s" and code not in CODES) or (kind != "s" and code is not None):
        raise ValueError("Invalid status callback")
    data = f"yg:{kind}:{tag}:{index}:{version}" + (f":{code}" if code else "")
    if len(data.encode()) > 64:
        raise ValueError("Callback too long")
    return data


def next_unanswered(tasks: Sequence[Task], answers: Mapping[str, Answer]) -> int | None:
    return next((i for i, t in enumerate(tasks) if not answers.get(t.uuid, Answer()).answered), None)


def answered_count(tasks: Sequence[Task], answers: Mapping[str, Answer]) -> int:
    return sum(answers.get(t.uuid, Answer()).answered for t in tasks)


def initial_view(tasks: Sequence[Task], answers: Mapping[str, Answer]) -> View:
    index = next_unanswered(tasks, answers)
    return View("menu") if index is None else View("task", index)


def after_status_saved(tasks: Sequence[Task], answers: Mapping[str, Answer], current: View) -> View:
    """Call ONLY after the actual status has been durably saved. No writes here."""
    if current.kind != "task" or current.index is None or not 0 <= current.index < len(tasks):
        raise ValueError("Not a task view")
    if not answers.get(tasks[current.index].uuid, Answer()).answered:
        raise ValueError("Status has not been saved")
    return View("menu") if current.revision else initial_view(tasks, answers)


def after_comment_saved(current: View) -> View:
    if current.kind != "comment" or current.index is None:
        raise ValueError("Not a comment view")
    return View("task", current.index, current.revision)


def should_remind(tasks: Sequence[Task], answers: Mapping[str, Answer], *, delivered: bool,
                  admitted: bool, dm_ok: bool, window_open: bool) -> bool:
    return bool(delivered and admitted and dm_ok and window_open and next_unanswered(tasks, answers) is not None)


def _screen(text: str, rows: list[list[dict]]) -> Screen:
    return Screen(text, {"inline_keyboard": rows})


def render_task(tasks: Sequence[Task], answers: Mapping[str, Answer], view: View, *,
                tag: str, version: int, team_base: str | None, editable: bool = True) -> Screen:
    if view.kind not in {"task", "comment"} or view.index is None or not 0 <= view.index < len(tasks):
        raise ValueError("Task index is invalid")
    i = view.index
    task = tasks[i]
    ans = answers.get(task.uuid, Answer())
    title = escape(clip(task.title, 450), quote=False)
    url = card_url(team_base, task.public_id)
    title = f'<b><a href="{escape(url, quote=True)}">{title}</a></b>' if url else f"<b>{title}</b>"
    lines = [f"Поручение {i + 1} из {len(tasks)}", "", title,
             f"Состояние: {escape(clip(task.column, 150), quote=False)}", "",
             f"Твой ответ: <b>{STATUS.get(ans.status, 'Не указан')}</b>", ""]
    if ans.comment:
        # Never truncate the stored comment; this is only its displayed preview.
        lines += ["Твой комментарий:", f"<blockquote>{escape(clip(ans.comment, 3000), quote=False)}</blockquote>"]
    else:
        lines += ["Комментария нет"]
    def b(kind: str, label: str, code: str | None = None) -> dict:
        return button(label, callback(kind, tag, i, version, code))
    if not editable:
        lines += ["", "Срок ответа истёк"]
        return _screen("\n".join(lines), [[b("m", "‹ Главное")]])
    if view.kind == "comment":
        lines += ["", "Пришли комментарий одним сообщением."]
        return _screen("\n".join(lines), [[b("x", "Отмена")]])
    status_buttons = [b("s", ("✓ " if ans.status == status else "") + STATUS[status], code)
                      for code, status in CODES.items()]
    rows = [status_buttons[:2], status_buttons[2:],
            [b("c", "✏️ Изменить комментарий" if ans.comment else "✏️ Добавить комментарий")]]
    if view.revision:
        rows.append([b("m", "‹ Главное")])
    return _screen("\n".join(lines), rows)


def render_menu(tasks: Sequence[Task], answers: Mapping[str, Answer], *, tag: str,
                version: int, deadline: str = "вторник, 21:30", editable: bool = True,
                progress_text: str | None = None, note: str | None = None) -> Screen:
    count = answered_count(tasks, answers)
    if progress_text is not None:
        progress = progress_text
    elif not tasks:
        progress = "Назначенных поручений нет"
    elif count == len(tasks):
        progress = f"На все поручения отвечено ({count} из {len(tasks)})."
    else:
        progress = f"Отвечено: {count} из {len(tasks)}\nОсталось ответить: {len(tasks)-count}"
    rows = []
    if tasks and count != len(tasks) and editable and progress_text is None:
        rows.append([button("Продолжить опрос", callback("r", tag, 0, version))])
    if progress_text is None:
        rows.append([button(f"Мои поручения · {len(tasks)}", callback("l", tag, 0, version))])
    rows.append([button("Как это работает", callback("h", tag, 0, version))])
    suffix = f"До собрания: {escape(deadline, quote=False)}" if editable else "Опрос завершён"
    text = f"<b>Секретарь коммуны</b>\n\n{suffix}\n\n{escape(progress, quote=False)}"
    if note:
        text += f"\n\n{escape(note, quote=False)}"
    return _screen(text, rows)


def render_list(tasks: Sequence[Task], answers: Mapping[str, Answer], *, tag: str, version: int) -> Screen:
    # One row per task, no next/previous or page index. For exceptionally large
    # lists, the integration may split into multiple messages shown together.
    rows = [[button(("✓ " if answers.get(t.uuid, Answer()).answered else "○ ") + clip(t.title, 58),
                    callback("o", tag, i, version))] for i, t in enumerate(tasks)]
    rows.append([button("‹ Главное", callback("m", tag, 0, version))])
    return _screen(f"<b>Мои поручения</b>\n\nОтвечено: {answered_count(tasks, answers)} из {len(tasks)}", rows)


def render_help(*, tag: str, version: int, is_admin: bool = False) -> Screen:
    rows = []
    if is_admin:
        rows.append([button("⚙️ Администрирование", "am")])
    rows.append([button("‹ Главное", callback("m", tag, 0, version))])
    return _screen("Выбери статус поручения. После ответа откроется следующее неотвеченное.\n"
                   "Добавить или изменить комментарий и ответ можно через «Мои поручения» до 21:30.",
                   rows)
