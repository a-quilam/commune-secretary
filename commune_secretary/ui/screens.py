"""Экраны бота «Секретарь коммуны»: чистые функции, без Telegram.

Каждая функция возвращает domain.Screen (текст + клавиатура из Btn).
Язык простой, человеческий; эмодзи только функциональные.
"""

from __future__ import annotations

from math import ceil

from ..domain import Btn, Question, Screen, encode_q

WEEKDAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

NAV_MAIN = Btn("↩️ Главное", "mn")
NAV_LIST = Btn("↩️ Мои вопросы", "qs")

TITLE_LIMIT = 60
LIST_CLIP = 40
EXCERPT_LIMIT = 100
COMMENT_CLIP = 80
PER_PAGE = 8


def title_of(q: Question) -> str:
    """Заголовок вопроса: первые ~60 символов первой строки исходного текста."""
    line = (q.source_text or "").strip().split("\n", 1)[0].strip()
    return line[:TITLE_LIMIT]


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _excerpt(q: Question) -> str:
    """Короткая цитата исходной записи для экрана вопроса."""
    parts = (q.source_text or "").strip().split("\n", 1)
    line = parts[0].strip()
    rest = line[TITLE_LIMIT:].strip() if len(line) > TITLE_LIMIT else ""
    if not rest and len(parts) > 1:
        rest = parts[1].strip()
    return _clip(rest, EXCERPT_LIMIT) if rest else "—"


def main_screen(display_name: str, stats: dict, session_active: bool) -> Screen:
    """Главный экран. stats: total/tq, done, open, deadline_str."""
    total = int(stats.get("total", stats.get("tq", 0)))
    done = int(stats.get("done", 0))
    open_count = int(stats.get("open", total - done))
    deadline = stats.get("deadline_str") or "вторник, 21:30"

    lines = ["📋 Секретарь коммуны", "", f"До собрания: {deadline}", ""]
    if total:
        lines += [f"Твои вопросы: {total}", f"Отвечено: {done}", f"Без ответа: {open_count}"]
    else:
        lines += ["Твоих вопросов нет"]

    if not session_active:
        lines += ["", "Сейчас нет активной сессии"]
        return Screen("\n".join(lines), ((Btn("ℹ️ Как это работает", "hp"),),))

    if total:
        kb = (
            (Btn("📋 Мои вопросы", "qs"), Btn("🔄 Обновить", "rf")),
            (Btn("ℹ️ Как это работает", "hp"),),
        )
    else:
        kb = ((Btn("ℹ️ Как это работает", "hp"),),)
    return Screen("\n".join(lines), kb)


def questions_list_screen(
    items: list[tuple[int, str, str]], unanswered_first: bool = True
) -> Screen:
    """items: (qid, title, icon_status). Кнопки по 2 в строке, незакрытые сверху."""
    if unanswered_first:
        items = sorted(items, key=lambda it: it[2] == "✅")
    if not items:
        return Screen("📋 Твоих вопросов нет.", ((NAV_MAIN,),))
    rows: list[tuple[Btn, ...]] = []
    for i in range(0, len(items), 2):
        row = [
            Btn(f"{icon} {_clip(t, LIST_CLIP)}", encode_q(qid, 0, "op"))
            for qid, t, icon in items[i : i + 2]
        ]
        rows.append(tuple(row))
    rows.append((NAV_MAIN,))
    text = "📋 Твои вопросы\n\nНезакрытые — сверху. Нажми на вопрос, чтобы ответить."
    return Screen(text, tuple(rows))


def question_screen(
    q: Question, idx: int, total: int, member_name_of_assignee: str | None = None
) -> Screen:
    """Экран одного вопроса со статусными кнопками.

    callback_data строится через encode_q(qid, q.version, ...) — устаревшие
    кнопки автоматически невалидны после любого изменения вопроса.
    """
    t = title_of(q)
    if q.not_task:
        text = (
            f"✋ Не задача\n\n«{t}»\n\nЭтот вопрос убран из твоего списка. "
            "Он попадёт в протокол как обсуждение или вопрос на решение собрания."
        )
        return Screen(text, ((NAV_LIST,),))

    own = f"q{q.id}:{q.version}:"
    lines = [
        f"Вопрос {idx}/{total}" if total else "Вопрос",
        "",
        t,
        "",
        "Последняя запись:",
        f"«{_excerpt(q)}»",
        "",
        f"Статус: {q.status.icon} {q.status.title}",
    ]
    if q.comment:
        lines += [f"Комментарий: {_clip(q.comment, COMMENT_CLIP)}"]
    lines += ["", "Что сейчас с этим вопросом?"]

    kb = (
        (Btn("✅ Сделано", own + "st:d"), Btn("🔄 В работе", own + "st:i")),
        (Btn("💤 Без изменений", own + "st:u"), Btn("🧱 Препятствие", own + "st:b")),
        (Btn("🗳️ Нужно решение", own + "st:r"),),
        (Btn("💬 Комментарий", own + "cm"),),
        (Btn("👤 Другой ответственный", own + "fw:0"),),
        (Btn("❌ Это не задача", own + "nt"),),
        (Btn("◀️ Назад", own + "pv"), Btn("Далее ▶️", own + "nx")),
    )
    return Screen("\n".join(lines), kb)


def members_screen(q: Question, members: list, page: int, per_page: int = PER_PAGE) -> Screen:
    """Список участников для передачи вопроса. До per_page имён, 2 колонки."""
    pages = max(1, ceil(len(members) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = members[page * per_page : (page + 1) * per_page]

    rows: list[tuple[Btn, ...]] = []
    for i in range(0, len(chunk), 2):
        row = [
            Btn(f"👤 {m.display_name}", encode_q(q.id, q.version, "to", str(m.tg_user_id)))
            for m in chunk[i : i + 2]
        ]
        rows.append(tuple(row))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(Btn("◀️", encode_q(q.id, q.version, "fw", str(page - 1))))
        if page < pages - 1:
            nav.append(Btn("▶️", encode_q(q.id, q.version, "fw", str(page + 1))))
        rows.append(tuple(nav))
    rows.append((Btn("↩️ Назад", encode_q(q.id, q.version, "op")),))

    t = title_of(q)
    text = f"👥 Кому передать вопрос?\n\n«{t}»"
    if not members:
        text += "\n\nЗарегистрированных участников пока нет."
    elif pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
    return Screen(text, tuple(rows))


def comment_prompt_screen(q: Question) -> Screen:
    return Screen(
        f"💬 Комментарий к «{title_of(q)}»\n\nНапиши комментарий обычным сообщением. Пустой — отмена.",
        ((Btn("↩️ Отмена", encode_q(q.id, q.version, "op")),),),
        edit_mode="comment",
        edit_qid=q.id,
    )


def all_done_screen() -> Screen:
    return Screen(
        "✅ Всё готово\n\nТы ответил на все текущие вопросы.\n\nДо 21:30 можно изменить ответы",
        ((Btn("📋 Посмотреть ответы", "qs"),),),
    )


def help_screen(name: str, member_registered: bool) -> Screen:
    lines = [
        "ℹ️ Как это работает",
        "",
        "1. Раз в неделю в общую группу присылают протокол собрания.",
        "2. Я разбираю его на вопросы и каждому пришлю его часть в личку.",
        "3. Ты отвечаешь кнопками: ✅ сделано, 🔄 в работе, 💤 без изменений, 🧱 застопорилось, 🗳️ нужно решение.",
        "4. Вопрос можно передать другому (👤) или пометить «не задача» (❌).",
        "5. Перед собранием я соберу всё в свежий протокол.",
    ]
    if member_registered:
        lines += ["", f"Ты в списке как {name}. Имя можно поменять кнопкой ниже."]
    else:
        lines += ["", "Ты пока не зарегистрирован — нажми /start в общем чате."]
    return Screen("\n".join(lines), ((Btn("✏️ Моё имя", "nme"),), (NAV_MAIN,)))


def name_screen(current: str) -> Screen:
    lines = ["✏️ Как тебя записать в протоколе?", "", "Пришли имя обычным сообщением."]
    if current:
        lines += ["", f"Сейчас записан как: {current}"]
    return Screen("\n".join(lines), ((NAV_MAIN,),), edit_mode="name")


def welcome_screen(name: str, first_time: bool) -> Screen:
    if first_time:
        text = (
            f"Привет, {name}! Ты зарегистрирован. К следующему собранию пришлю твои вопросы сюда."
        )
    else:
        text = (
            f"С возвращением, {name}! Ты уже в списке. К следующему собранию пришлю вопросы сюда."
        )
    return Screen(text, ((Btn("ℹ️ Как это работает", "hp"),),))


def stale_screen() -> Screen:
    """Экран для устаревших кнопок (обычно достаточно alert)."""
    return Screen("⏳ Эти кнопки устарели")
