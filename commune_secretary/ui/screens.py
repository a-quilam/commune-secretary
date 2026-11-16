"""Экраны бота «Секретарь коммуны» v2: чистые функции, без Telegram.

Каждая функция возвращает domain.Screen (текст + клавиатура из Btn).
Состав и клавиатуры зафиксированы ТЗ UX v2.0 (docs/UX_V2_SPEC.md §10–29);
изменять тексты/кнопки вне ТЗ запрещено.
"""

from __future__ import annotations

from math import ceil

from ..domain import (
    Btn,
    NameRequest,
    Question,
    Screen,
    encode_admin,
    encode_q,
    encode_request,
)
from ..membership import is_synthetic_id

WEEKDAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

TITLE_LIMIT = 60
LIST_CLIP = 40
EXCERPT_LIMIT = 100
COMMENT_CLIP = 80
PER_PAGE = 8

# Коды статусов v2 (UI-01/UI-04): "w" = Status.DISCUSSION (см. STATUS_CODES)
BTN_DONE = "✅ Сделано"
BTN_WORK = "🛠 В работе"
BTN_UNCHANGED = "💤 Без изменений"
BTN_DISCUSS = "🗣 Нужно обсудить"


def title_of(q: Question) -> str:
    """Заголовок вопроса: первые ~60 символов первой строки исходного текста."""
    line = (q.source_text or "").strip().split("\n", 1)[0].strip()
    return line[:TITLE_LIMIT]


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _list_title(q: Question) -> str:
    """Краткий заголовок для строки списка (UI-02): первые значимые символы."""
    return _clip(q.source_text or "", LIST_CLIP)


def _status_row(q: Question) -> str:
    return f"Статус: {q.status.icon} {q.status.title}"


# ==== UI-01: персональный вопрос ====


def question_screen(
    q: Question,
    idx: int,
    total: int,
    member_name_of_assignee: str | None = None,
) -> Screen:
    """Экран одного вопроса (UI-01 §10): 4 статуса + нижняя строка навигации.

    idx — позиция в очереди пользователя (1..n), total — размер очереди.
    Нижняя строка по положению: единственный → Ошибка; первый → Ошибка+▶️;
    последний → ◀️+Ошибка; средний → ◀️+Ошибка+▶️. Стрелки ровно «◀️»/«▶️».
    """
    own = f"q{q.id}:{q.version}:"
    lines = [f"Вопрос {idx}/{total}" if total else "Вопрос", "", (q.source_text or "").strip()]
    lines += ["", _status_row(q)]
    if q.comment:
        lines += [f"Комментарий: {_clip(q.comment, COMMENT_CLIP)}"]
    lines += ["", "Что сейчас с этим вопросом?"]

    err = Btn("⚠️ Ошибка", own + "er")
    if total <= 1:
        bottom: tuple[Btn, ...] = (err,)
    elif idx <= 1:
        bottom = (err, Btn("▶️", own + "nx"))
    elif idx >= total:
        bottom = (Btn("◀️", own + "pv"), err)
    else:
        bottom = (Btn("◀️", own + "pv"), err, Btn("▶️", own + "nx"))
    kb = (
        (Btn(BTN_DONE, own + "st:d"), Btn(BTN_WORK, own + "st:i")),
        (Btn(BTN_UNCHANGED, own + "st:u"), Btn(BTN_DISCUSS, own + "st:w")),
        bottom,
    )
    return Screen("\n".join(lines), kb)


# ==== UI-02: «Мои вопросы» ====


def questions_list_screen(items: list[tuple[int, str, str]], page: int = 0) -> Screen:
    """Список вопросов (UI-02 §11). items уже упорядочены контроллером:
    (qid, краткий заголовок, иконка статуса). Пагинация по 8, qs<page>.
    Каждая строка: [иконка + заголовок] (op) | 💬 (cm).
    """
    if not items:
        return no_questions_screen()
    pages = max(1, ceil(len(items) / PER_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = items[page * PER_PAGE : (page + 1) * PER_PAGE]
    total = len(items)
    done = sum(1 for it in items if it[2] != "⚪")
    text = (
        "📋 Мои вопросы\n\n" + f"Всего: {total} · Отвечено: {done} · Без ответа: {total - done}\n"
    )
    rows: list[tuple[Btn, ...]] = []
    for qid, title, icon in chunk:
        rows.append(
            (
                Btn(f"{icon} {_clip(title, LIST_CLIP)}", encode_q(qid, 0, "op")),
                Btn("💬", encode_q(qid, 0, "cm")),
            )
        )
    if pages > 1:
        nav: list[Btn] = []
        if page > 0:
            nav.append(Btn("◀️", f"qs{page - 1}" if page - 1 else "qs"))
        if page < pages - 1:
            nav.append(Btn("▶️", f"qs{page + 1}"))
        rows.append(tuple(nav))
    rows.append((Btn("◀️ Назад", "mn"),))
    return Screen(text, tuple(rows))


def no_questions_screen() -> Screen:
    """UI-11 (§20): пустой список вопросов."""
    return Screen(
        "📋 Мои вопросы\n\nСейчас у тебя нет назначенных вопросов",
        ((Btn("◀️ Главное", "mn"),),),
    )


# ==== UI-03: комментарий ====


def comment_prompt_screen(q: Question) -> Screen:
    """UI-03 (§12): просьба прислать комментарий следующим сообщением."""
    lines = ["💬 Комментарий к вопросу", "", (q.source_text or "").strip(), ""]
    if q.comment:
        lines += [f"Текущий комментарий: {_clip(q.comment, COMMENT_CLIP)}", ""]
    lines.append("Отправь комментарий следующим сообщением.")
    if q.comment:
        lines.append("Новое сообщение заменит старый.")
    return Screen(
        "\n".join(lines),
        ((Btn("❌ Отмена", encode_q(q.id, q.version, "op")),),),
        edit_mode="comment",
        edit_qid=q.id,
    )


# ==== UI-04: статус для черновика комментария ====


def comment_status_screen(q: Question, draft: str) -> Screen:
    """UI-04 (§13): выбор статуса для сохранённого черновика комментария."""
    own = f"q{q.id}:{q.version}:"
    text = "💬 Выбери статус\n\n" + draft
    kb = (
        (Btn(BTN_DONE, own + "st:d"), Btn(BTN_WORK, own + "st:i")),
        (Btn(BTN_UNCHANGED, own + "st:u"), Btn(BTN_DISCUSS, own + "st:w")),
        (Btn("❌ Отмена", encode_q(q.id, q.version, "op")),),
    )
    return Screen(text, kb, edit_mode=None, edit_qid=None)


# ==== UI-05: ошибка ====


def error_menu_screen(q: Question) -> Screen:
    """UI-05 (§14): что не так с вопросом."""
    own = f"q{q.id}:{q.version}:"
    text = "⚠️ Что не так с вопросом?\n\n" + (q.source_text or "").strip()
    kb = (
        (Btn("👤 Другой ответственный", own + "fw:0"),),
        (Btn("❌ Это не задача", own + "nt"),),
        (Btn("◀️ Назад", encode_q(q.id, q.version, "op")),),
    )
    return Screen(text, kb)


# ==== UI-06: другой ответственный ====


def members_screen(q: Question, members: list, page: int, per_page: int = PER_PAGE) -> Screen:
    """Список участников для передачи вопроса (UI-06 §15). 2 в строке, ≤8 на
    страницу, ACTIVE кроме текущего ответственного (фильтрует контроллер)."""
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
    rows.append((Btn("❌ Отмена", encode_q(q.id, q.version, "op")),))

    text = "👤 Кому передать вопрос?\n\n" + (q.source_text or "").strip()
    if not members:
        text += "\n\nЗарегистрированных участников пока нет."
    elif pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
    return Screen(text, tuple(rows))


# ==== UI-07: это не задача ====


def not_task_screen(q: Question) -> Screen:
    """UI-07 (§16): переклассификация пункта БЕЗ обращения к LLM.

    Участник сам выбирает категорию: «Общее решение» (decision) или
    «Обсуждение» (discussion). Выбор сохраняется прямо в БД (nc_to_fields);
    никакого запроса к модели по нажатию кнопки не делается.
    """
    own = f"q{q.id}:{q.version}:"
    text = (
        "❌ Это не задача\n\nКак правильно определить этот пункт?\n\n"
        + (q.source_text or "").strip()
    )
    kb = (
        (Btn("🗳 Общее решение", own + "nc:r"), Btn("💬 Обсуждение", own + "nc:d")),
        (Btn("◀️ Назад", encode_q(q.id, q.version, "op")),),
    )
    return Screen(text, kb)


# ==== UI-08: главная ====


def main_screen(
    display_name: str,
    stats: dict,
    session_active: bool,
    is_admin: bool = False,
) -> Screen:
    """Главная (UI-08 §17). stats: total/done/open/deadline_str. Кнопки
    «Обновить» нет. «👤 Моё имя» и «⚙️ Администрирование» живут на экране
    «Как это работает» (help_screen); is_admin оставлен для совместимости
    вызовов и на клавиатуру не влияет."""
    total = int(stats.get("total", stats.get("tq", 0)))
    done = int(stats.get("done", 0))
    open_count = int(stats.get("open", total - done))
    deadline = stats.get("deadline_str") or "вторник, 21:30"

    lines = ["📋 Секретарь коммуны", "", f"До собрания: {deadline}", ""]
    if total:
        lines += [f"Твои вопросы: {total} / Отвечено: {done} / Без ответа: {open_count}"]
    else:
        lines += ["Твоих вопросов нет"]

    kb = [
        (Btn("📋 Мои вопросы", "qs"),),
        (Btn("ℹ️ Как это работает", "hp"),),
    ]
    return Screen("\n".join(lines), tuple(kb))


# ==== UI-09: как это работает ====


def help_screen(name: str, member_registered: bool, is_admin: bool = False) -> Screen:
    lines = [
        "ℹ️ Как это работает",
        "",
        "• Бот получает протокол собрания из общего чата.",
        "• Определяет ответственных по пунктам.",
        "• Присылает каждому его вопросы в личку.",
        "• Ты выбираешь статус кнопками на экране вопроса.",
        "• Можно добавить комментарий (💬 в списке) или исправить ошибку (⚠️).",
        "• К дедлайну бот публикует обновлённый протокол.",
    ]
    kb = [(Btn("👤 Моё имя", "nme"),)]
    if is_admin:
        kb.append((Btn("⚙️ Администрирование", "am"),))
    kb.append((Btn("◀️ Назад", "mn"),))
    return Screen("\n".join(lines), tuple(kb))


# ==== UI-10: моё имя ====


def name_screen(current: str, variants: list[str] | None = None) -> Screen:
    """UI-10 (§19): основное имя + варианты; кнопка изменения имени.

    «Назад» ведёт на главную (UI-08): UI-10 открывается из «Как это работает»
    (и из главной), поэтому возврат — главная, а не повторный показ этого же
    экрана (был self-loop «nme» -> «nme»).
    """
    lines = [f"Основное имя: {current or '—'}"]
    if variants:
        lines.append("Варианты: " + ", ".join(variants))
    kb = ((Btn("✏️ Изменить имя", "enme"),), (Btn("◀️ Назад", "mn"),))
    return Screen("\n".join(lines), kb, edit_mode=None)


def name_edit_screen() -> Screen:
    """Экран ввода нового имени (UI-10, enme): edit_mode='name'."""
    return Screen(
        "Пришли новое имя обычным сообщением",
        ((Btn("◀️ Назад", "nme"),),),
        edit_mode="name",
    )


# ==== UI-11: нет вопросов ==== (no_questions_screen выше)


# ==== UI-12: сбор завершён ====


def collection_closed_screen() -> Screen:
    """UI-12 (§21): сессия закрыта/дедлайн прошёл — мутации недоступны."""
    return Screen(
        "📋 Сбор ответов завершён\n\nОтветы учтены в итоговом протоколе.",
        ((Btn("🏠 Главное", "mn"),),),
    )


# ==== UI-13/14/15/16: администрирование ====


def admin_screen(
    members: list,
    page: int,
    summary: str = "",
    per_page: int = PER_PAGE,
    pending_count: int = 0,
) -> Screen:
    """UI-13 (§24): админка. Ровно 2 КНОПКИ в строке ([@username] | 🗑️),
    ≤8 участников на страницу, пагинация ap:<page>, низ: Назад | Архив.

    members — уже ACTIVE-список (roster.list_for_admin).
    pending_count>0 — есть зарегистрировавшиеся и ждущие допуска: появляется
    кнопка «⏳ Ожидают» (aw) — единственный путь допуска (P0-авторизация).
    """
    pages = max(1, ceil(len(members) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = members[page * per_page : (page + 1) * per_page]

    rows: list[tuple[Btn, ...]] = [(Btn("➕ Добавить участника", "ad"),)]
    if pending_count:
        rows.append((Btn(f"⏳ Ожидают допуска: {pending_count}", "aw"),))
    for m in chunk:
        label = member_label(m)
        rows.append(
            (
                Btn(label, encode_admin("c", m.tg_user_id)),
                Btn("🗑️", encode_admin("x", m.tg_user_id)),
            )
        )
    if pages > 1:
        nav: list[Btn] = []
        if page > 0:
            nav.append(Btn("◀️", encode_admin("p", page - 1)))
        if page < pages - 1:
            nav.append(Btn("▶️", encode_admin("p", page + 1)))
        rows.append(tuple(nav))
    rows.append((Btn("◀️ Назад", "mn"), Btn("🗄️ Архив", "al")))

    text = "⚙️ Администрирование"
    if summary:
        text += "\n\n" + summary
    if not members:
        text += "\n\nАктивных участников пока нет."
    return Screen(text, tuple(rows))


def member_card_screen(m) -> Screen:
    """UI-14 (§25): username, основное имя, все варианты. Только просмотр."""
    lines = ["👤 Карточка участника", ""]
    lines.append("Username: " + (f"@{m.username}" if m.username else "—"))
    lines.append(f"Основное имя: {m.display_name}")
    if m.name_variants:
        lines.append("Варианты: " + ", ".join(m.name_variants))
    return Screen("\n".join(lines), ((Btn("◀️ Назад", "ab"),),))


def add_member_screen() -> Screen:
    """UI-15 (§26): просьба прислать @username; edit_mode='add_member'."""
    return Screen(
        "➕ Добавить участника\n\nОтправь Telegram-ник нового участника в формате @username",
        ((Btn("❌ Отмена", "ab"),),),
        edit_mode="add_member",
    )


def archive_screen(members: list, page: int, per_page: int = PER_PAGE) -> Screen:
    """UI-16 (§27): архив. Строки [@username] | ♻️ (r:<uid>), ≤8 на страницу."""
    pages = max(1, ceil(len(members) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = members[page * per_page : (page + 1) * per_page]

    rows: list[tuple[Btn, ...]] = []
    for m in chunk:
        rows.append(
            (
                Btn(member_label(m), encode_admin("c", m.tg_user_id)),
                Btn("♻️", encode_admin("r", m.tg_user_id)),
            )
        )
    if pages > 1:
        nav: list[Btn] = []
        if page > 0:
            nav.append(Btn("◀️", encode_admin("g", page - 1)))
        if page < pages - 1:
            nav.append(Btn("▶️", encode_admin("g", page + 1)))
        rows.append(tuple(nav))
    rows.append((Btn("◀️ Назад", "ab"),))

    text = "🗄️ Архив"
    if not members:
        text += "\n\nАрхив пуст."
    return Screen(text, tuple(rows))


def pending_list_screen(members: list, page: int, per_page: int = PER_PAGE) -> Screen:
    """UI-13b: ожидающие допуска (PENDING с реальным id, прошли /start).

    Одна кнопка на участника: «✅ <@username>» (ay:<uid>) — допуск действием
    суперадмина. ≤8 на страницу, пагинация aw<page>, низ — Назад.
    """
    pages = max(1, ceil(len(members) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = members[page * per_page : (page + 1) * per_page]

    rows: list[tuple[Btn, ...]] = []
    for m in chunk:
        rows.append((Btn(f"✅ {member_label(m)}", encode_admin("y", m.tg_user_id)),))
    if pages > 1:
        nav: list[Btn] = []
        if page > 0:
            nav.append(Btn("◀️", encode_admin("w", page - 1)))
        if page < pages - 1:
            nav.append(Btn("▶️", encode_admin("w", page + 1)))
        rows.append(tuple(nav))
    rows.append((Btn("◀️ Назад", "am"),))

    text = "⏳ Ожидают допуска"
    if not members:
        text += "\n\nЗаявок на допуск нет."
    else:
        text += "\n\nНажми «✅», чтобы открыть участнику доступ к опросам."
    return Screen(text, tuple(rows))


# ==== UI-17: кто это? ====


def whois_screen(req: NameRequest, members: list, page: int = 0) -> Screen:
    """UI-17 (§29): запрос распознавания имени. Все ACTIVE, ≤8 на страницу."""
    pages = max(1, ceil(len(members) / PER_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = members[page * PER_PAGE : (page + 1) * PER_PAGE]

    rows: list[tuple[Btn, ...]] = []
    for m in chunk:
        rows.append((Btn(m.display_name, encode_request(req.id, "pk", str(m.tg_user_id))),))
    if pages > 1:
        nav: list[Btn] = []
        if page > 0:
            nav.append(Btn("◀️", encode_request(req.id, "pg", str(page - 1))))
        if page < pages - 1:
            nav.append(Btn("▶️", encode_request(req.id, "pg", str(page + 1))))
        rows.append(tuple(nav))
    rows.append((Btn("Не знаю", encode_request(req.id, "nk")),))
    rows.append((Btn("Никого из списка", encode_request(req.id, "nn")),))

    text = f"❓ Кто такой «{req.raw_name}»?\n\nКому из коммунаров принадлежит это имя?"
    return Screen(text, tuple(rows))


def whois_username_screen(rid: int) -> Screen:
    """UI-17/§29.3: ввод username после «Никого из списка». Отмена ТОЛЬКО
    прячет экран (запрос остаётся USERNAME-state)."""
    return Screen(
        "Пришли Telegram-username нового участника в формате @username",
        ((Btn("❌ Отмена", encode_request(rid, "hd")),),),
        edit_mode="wusr",
        edit_qid=rid,
    )


# ==== служебные ====


def pending_screen() -> Screen:
    """/start от PENDING с реальным id (§22.3)."""
    return Screen(
        "Регистрация ещё не завершена: тебя добавили в список, но активация "
        "пока не подтверждена. Нажми /start в общем чате позже.",
        ((Btn("ℹ️ Как это работает", "hp"),),),
    )


def archived_screen() -> Screen:
    """/start от ARCHIVED (§22.3): без кнопок."""
    return Screen("Участие в опросах сейчас недоступно: запись в архиве.", ())


def outsider_screen() -> Screen:
    """/start от постороннего при admin_gate=True (INV-09): без регистрации."""
    return Screen("У тебя нет доступа к опросам коммуны.", ((Btn("ℹ️ Как это работает", "hp"),),))


def stale_screen() -> Screen:
    """Экран для устаревших кнопок (обычно достаточно alert)."""
    return Screen("⏳ Эти кнопки устарели")


def alert_of(screen: Screen) -> Screen:
    return screen


def welcome_screen(name: str, first_time: bool) -> Screen:
    """Приветствие нового пользователя (совместимость прежних тестов).

    В v2 /start сразу открывает опрос/главную; welcome остаётся для первого
    контакта, когда вопросов ещё не было (§22.3: вопросов нет → главная;
    welcome используется приложением до первой сессии).
    """
    if first_time:
        text = (
            f"Привет, {name}! Ты зарегистрирован. К следующему собранию пришлю твои вопросы сюда."
        )
    else:
        text = (
            f"С возвращением, {name}! Ты уже в списке. К следующему собранию пришлю вопросы сюда."
        )
    kb = ((Btn("ℹ️ Как это работает", "hp"),),)
    return Screen(text, kb)


def all_done_screen() -> Screen:
    """Совместимость: прежний финал опроса. В v2 после последнего ответа
    открывается UI-02, поэтому экран больше не используется в потоке."""
    return Screen(
        "✅ Всё готово\n\nТы ответил на все текущие вопросы.\n\nДо 21:30 можно изменить ответы",
        ((Btn("📋 Посмотреть ответы", "qs"),),),
    )


def nc_to_fields(cat) -> dict:
    """Поля update_question для переклассификации (UI-07): not_task=True,
    статус по категории; version++ делает update_question."""
    status = "needs_decision" if cat.value == "decision" else "discussion"
    return {"not_task": True, "category": cat.value, "status": status}


def member_label(m) -> str:
    """Подпись участника в админ-списках (@username, резерв — имя · id)."""
    if m.username:
        return f"@{m.username}"
    if is_synthetic_id(m.tg_user_id):
        return f"{m.display_name}"
    return f"{m.display_name} · {m.tg_user_id}"
