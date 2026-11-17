"""Итоговый документ v3: самостоятельный структурированный отчёт + исходник.

Живой дефект 16.11.2026: публикация была нечитаемой смесью исходного текста и
фрагментов вопросов без понятных статусов. Причины: (1) рендерер вставлял
статусные строки внутрь дословного текста протокола, а не строил отчёт;
(2) rich-адаптер строил недопустимые RichText-узлы («plain»), Telegram отвечал
400 и часть публикации терялась.

Контракт v3 — два независимых документа:
  * СВОДКА (build_final_document): самостоятельный отчёт по вопросам —
    шапка (название, дата ИСХОДНОГО собрания, дата АКТУАЛИЗАЦИИ, число
    вопросов и сводка статусов), разделы «ЗАДАЧИ», «ПОВЕСТКА И ОБЩИЕ
    РЕШЕНИЯ», «ОБСУЖДЕНИЯ», «КТО НЕ ОТВЕТИЛ». Исходный текст протокола в
    сводку НЕ попадает.
  * ИСХОДНИК (build_source_document): дословный недельный корпус отдельным
    файлом-приложением; ни одна непустая строка источника не теряется.

Сводка детерминирована (без LLM): собирается из снимка (вопросы + статусы +
флаги + ответы) и данных о доставке опросов. Рендерер не выдумывает статусы:
используется словарь domain.Status (icon/title) как единственный источник.

Статус «нет ответа» и причины молчания различаются у КОНКРЕТНОГО вопроса:
«ответ не получен (опрос доставлен)», «опрос не доставлен», «не опрашивался
(тестовый режим)», «ответственный не зарегистрирован», «ответственный не
определён».
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from .clock import DEFAULT_TZ
from .domain import Category, Status

TG_TEXT_LIMIT = 4096

# Заголовки разделов сводки (точные строки документа).
TITLE = "📋 Актуализированный протокол"
TASKS_TITLE = "ЗАДАЧИ"
DECISIONS_TITLE = "ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ"
DISCUSSIONS_TITLE = "ОБСУЖДЕНИЯ"
UNANSWERED_TITLE = "КТО НЕ ОТВЕТИЛ"
NOT_REGISTERED_TITLE = "ОТВЕТСТВЕННЫЕ НЕ ЗАРЕГИСТРИРОВАНЫ"
SOURCE_TITLE = "📎 Исходный недельный протокол (дословно)"
SECTION_TITLES = (TASKS_TITLE, DECISIONS_TITLE, DISCUSSIONS_TITLE)

# Ведущий числовой маркер пункта: «1.» «12)» с пробелом после.
_NUM_MARK_RE = re.compile(r"^(\s*)(\d{1,3})([.)])(\s+)(.*)$", re.DOTALL)
# Дата в шапке протокола: «СОБРАНИЕ 26.01.26», «ПРОТОКОЛ 02.09.2026».
_SOURCE_DATE_RE = re.compile(
    r"^\s*(?:собрани\w*|протокол\w*)\b[^\n]{0,40}?(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})",
    re.IGNORECASE | re.MULTILINE,
)
# Дата словом: «собрание 13 января», «протокол от 2 февраля 2026».
_SOURCE_MONTH_DATE_RE = re.compile(
    r"^\s*(?:собрани\w*|протокол\w*)\b[^\n]{0,40}?(\d{1,2})\s+"
    r"(январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)\w*"
    r"(?:\s+(\d{2,4}))?",
    re.IGNORECASE | re.MULTILINE,
)
# Стемы месяцев (3 первые буквы) -> номер месяца.
_MONTH_STEMS = {
    "янв": 1,
    "фев": 2,
    "мар": 3,
    "апр": 4,
    "май": 5,
    "мая": 5,
    "июн": 6,
    "июл": 7,
    "авг": 8,
    "сен": 9,
    "окт": 10,
    "ноя": 11,
    "дек": 12,
}


@dataclass(frozen=True)
class FinalDoc:
    text: str
    filename: str
    is_long: bool
    # Якоря исходных фрагментов в порядке появления (для исходника §32).
    fragment_ids: tuple[str, ...] = field(default_factory=tuple)
    # Атомарные блоки-группы строк (перенос строки внутри группы недопустим при
    # делении на части: блок вопроса не рвётся посередине). Пустые группы
    # (визуальные пропуски) не хранятся — разделители восстанавливаются
    # пустой строкой между группами.
    groups: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    # Дословный исходник недельного корпуса — отдельным приложением (файлом).
    source_text: str = ""
    source_filename: str = "protocol_source.txt"


def _name_of(q: dict) -> str | None:
    """Кого показывать ответственным: последний адресат или исходный исполнитель."""
    hist = q.get("forward_history") or []
    if hist:
        return hist[-1].get("to_name") or q.get("assignee_name")
    return q.get("assignee_name") or q.get("owner_guess")


def _short_heading(text: str, limit: int = 90) -> str:
    """Короткий понятный заголовок блока: первая непустая строка без маркера."""
    line = ""
    for raw in (text or "").splitlines():
        if raw.strip():
            line = raw.strip()
            break
    line = _NUM_MARK_RE.sub(r"\5", line).strip()
    if len(line) > limit:
        line = line[: limit - 1].rstrip() + "…"
    return line or "(без формулировки)"


def _status_of(q: dict) -> tuple[str, str]:
    """(эмодзи, название) статуса из domain.Status — без выдуманных маппингов."""
    try:
        st = Status(q.get("status") or Status.NO_ANSWER.value)
    except ValueError:
        st = Status.NO_ANSWER
    return st.icon, st.title


def _norm_line(ln: str) -> str:
    """Нормализация строки для сверки сохранности: обрезка пробелов.

    Перенумерация в СВОДКЕ разрешена (короткие заголовки), поэтому сверка
    сохранности ведётся по ИСХОДНИКУ, где маркеры остаются дословными.
    """
    return ln.strip()


def _fmt_date(iso_value: str | None) -> str:
    """ISO -> дд.мм.гггг по московскому времени; иначе пусто."""
    if not iso_value:
        return ""
    try:
        dt = datetime.fromisoformat(iso_value)
    except (ValueError, TypeError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(DEFAULT_TZ))
    return dt.astimezone(ZoneInfo(DEFAULT_TZ)).strftime("%d.%m.%Y")


def source_meeting_date(snapshot: dict) -> str:
    """Дата ИСХОДНОГО собрания из шапки протокола (не дата отчёта!).

    «СОБРАНИЕ 26.01.26» -> «26.01.2026»; «Протокол собрания 13 января» ->
    «13.01.<год цикла>». Если в шапке даты нет — пусто: подставлять дату
    формирования отчёта вместо даты собрания запрещено (живой дефект:
    исходник подписывался следующим днём).
    """
    text = snapshot.get("protocol_text") or ""
    m = _SOURCE_DATE_RE.search(text)
    if m:
        day, month, year = m.group(1), m.group(2), m.group(3)
        if len(year) == 2:
            year = ("20" if int(year) < 70 else "19") + year
        return f"{int(day):02d}.{int(month):02d}.{year}"
    m = _SOURCE_MONTH_DATE_RE.search(text)
    if m:
        day = int(m.group(1))
        stem = m.group(2).lower()[:3]
        month = _MONTH_STEMS.get(stem)
        if month is None:
            return ""
        year = _year_near_cycle(snapshot, month)
        return f"{day:02d}.{month:02d}.{year}"
    return ""


def _year_near_cycle(snapshot: dict, month: int) -> str:
    """Год для даты без года: ближайший цикл, не позже конца недельного окна."""
    end = _parse_iso(snapshot.get("cycle_end"))
    if end is None:
        return ""
    year = end.year
    if month > end.month:
        year -= 1
    return str(year)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(DEFAULT_TZ))
    return dt.astimezone(ZoneInfo(DEFAULT_TZ))


def report_date(snapshot: dict) -> str:
    """Дата АКТУАЛИЗАЦИИ: момент фиксации снимка (MSK), иначе дедлайн цикла."""
    return _fmt_date(snapshot.get("taken_at")) or _fmt_date(snapshot.get("cycle_end"))


def _answer_state(q: dict, delivery: dict[int, dict], test_only: bool) -> str:
    """Причина/состояние ответа у КОНКРЕТНОГО вопроса (без ложных обвинений).

    Различаем: ответ получен; опрос доставлен и ответа нет; опрос не доставлен;
    не опрашивался (тестовый режим); ответственный не зарегистрирован; не
    определён. Молчание человека не приписывается, если вопрос ему не уходил.
    """
    if q.get("comment"):
        return ""
    aid = q.get("assignee_id")
    name = _name_of(q)
    if aid is None:
        if name:
            return "Ответственный не зарегистрирован — опрос не доставлялся"
        return "Ответственный не определён — опрос не доставлялся"
    row = delivery.get(int(aid))
    status = (row or {}).get("status")
    if status == "sent":
        return "Ответ не получен (опрос доставлен)"
    if test_only and row is None:
        return "Не опрашивался (тестовый режим)"
    if row is None:
        return "Опрос не доставлялся"
    return "Опрос не доставлен"


def _question_group(q: dict, no: int, delivery: dict[int, dict], test_only: bool) -> list[str]:
    """Один блок вопроса: нумерованный заголовок, ответственный, статус, ответ.

    Строка «Ответ:» появляется, когда есть что показать: комментарий
    участника, либо объяснение ОТСУТСТВИЯ ответа у вопроса без статуса
    (статус «нет ответа»). Если статус выбран, ответ уже выражен статусом —
    противоречивой пары «Статус: ✅ Сделано / Ответ: ответ не получен» нет.
    """
    icon, title = _status_of(q)
    lines = [f"{no}. {_short_heading(q.get('source_text') or '')}"]
    who = _name_of(q)
    lines.append(f"Ответственный: {who}" if who else "Ответственный: не определён")
    lines.append(f"Статус: {icon} {title}")
    comment = (q.get("comment") or "").strip()
    if comment:
        lines.append(f"Ответ: {comment}")
    elif (q.get("status") or Status.NO_ANSWER.value) == Status.NO_ANSWER.value:
        lines.append(f"Ответ: — {_answer_state(q, delivery, test_only)}")
    return lines


def _section_of(q: dict) -> str:
    """Раздел сводки: tasks / decisions / discussions."""
    cat = q.get("category")
    if cat == Category.TASK.value:
        return "tasks"
    if cat == Category.DECISION.value:
        return "decisions"
    if cat == Category.DISCUSSION.value:
        return "discussions"
    return "decisions" if q.get("not_task") else "tasks"


def build_final_document(snapshot: dict) -> FinalDoc:
    """Собрать СВОДКУ из снимка: шапка, разделы по категориям, кто не ответил."""
    questions = list(snapshot.get("questions") or [])
    source = build_source_document(snapshot)
    delivery = {
        int(r["user_id"]): r
        for r in (snapshot.get("poll_delivery") or [])
        if r.get("user_id") is not None
    }
    test_only = bool(snapshot.get("test_only"))

    groups: list[list[str]] = []

    def group(lines: list[str]) -> None:
        groups.append(lines)

    title_lines = [TITLE]
    meet = source_meeting_date(snapshot)
    if meet:
        title_lines.append(f"Собрание: {meet}")
    else:
        title_lines.append("Собрание: дата в шапке протокола не указана")
    rep = report_date(snapshot)
    if rep:
        title_lines.append(f"Актуализация: {rep} (МСК)")
    title_lines.append(f"Вопросов: {len(questions)}")
    counts: dict[str, int] = {}
    for q in questions:
        icon, title = _status_of(q)
        counts[f"{icon} {title}"] = counts.get(f"{icon} {title}", 0) + 1
    if counts:
        title_lines.append(
            "Статусы: " + " · ".join(f"{k} — {v}" for k, v in sorted(counts.items()))
        )
    group(title_lines)

    sections: dict[str, list[dict]] = {"tasks": [], "decisions": [], "discussions": []}
    for q in questions:
        sections[_section_of(q)].append(q)

    for section_title, key in (
        (TASKS_TITLE, "tasks"),
        (DECISIONS_TITLE, "decisions"),
        (DISCUSSIONS_TITLE, "discussions"),
    ):
        entries = sections[key]
        group([section_title])
        if not entries:
            group(["Вопросов в этом разделе нет."])
            continue
        for no, q in enumerate(entries, start=1):
            group(_question_group(q, no, delivery, test_only))

    # Кто не ответил: только те, кому опрос ДЕЙСТВИТЕЛЬНО доставлялся.
    sent_users = {
        uid for uid, row in delivery.items() if (row or {}).get("status") == "sent"
    }
    silent: list[str] = []
    undelivered: list[str] = []
    for uid in sorted(delivery):
        row = delivery[uid] or {}
        if row.get("status") == "sent":
            continue
        name = row.get("display_name") or str(uid)
        undelivered.append(f"{name} — опрос не доставлен ({row.get('status')})")
    names_by_uid: dict[int, str] = {}
    for q in questions:
        aid = q.get("assignee_id")
        if aid is None:
            continue
        names_by_uid[int(aid)] = _name_of(q) or str(aid)
        if (
            int(aid) in sent_users
            and (q.get("status") or Status.NO_ANSWER.value) == Status.NO_ANSWER.value
            and not (q.get("comment") or "").strip()
        ):
            nm = _name_of(q) or str(aid)
            if nm not in silent:
                silent.append(nm)
    for uid in sorted(sent_users):
        if uid not in names_by_uid:
            row = delivery.get(uid) or {}
            name = row.get("display_name") or row.get("user_name")
            silent.append(name or str(uid))
    group([UNANSWERED_TITLE])
    if not silent and not undelivered:
        group(["Все, кому доставлялся опрос, ответили."])
    else:
        if silent:
            group(["Получили опрос и не ответили: " + ", ".join(silent)])
        else:
            group(["Получивших опрос и не ответивших нет."])
        if undelivered:
            group(["Опрос не доставлялся: " + "; ".join(undelivered)])
    if test_only:
        not_polled = [
            (_name_of(q) or str(q.get("assignee_id")))
            for q in questions
            if q.get("assignee_id") is None and (q.get("assignee_name") or q.get("owner_guess"))
        ]
        uniq = sorted({n for n in not_polled if n})
        if uniq:
            group(["Не опрашивались (тестовый режим, ответственный без Telegram-ID): " + ", ".join(uniq)])

    unregistered = sorted(
        {
            (q.get("assignee_name") or q.get("owner_guess"))
            for q in questions
            if q.get("assignee_id") is None and (q.get("assignee_name") or q.get("owner_guess"))
        }
    )
    if unregistered:
        group([NOT_REGISTERED_TITLE, ", ".join(unregistered)])

    text = "\n\n".join("\n".join(g) for g in groups).rstrip() + "\n"
    filename = f"protocol_{((rep or '').replace('.', '') or 'unknown')}.txt"
    return FinalDoc(
        text=text,
        filename=filename,
        is_long=len(text) > TG_TEXT_LIMIT,
        fragment_ids=(),
        groups=tuple(tuple(g) for g in groups),
        source_text=source.text,
        source_filename=source.filename,
    )


def build_source_document(snapshot: dict) -> FinalDoc:
    """Дословный исходник недельного корпуса (приложение отдельным файлом).

    Каждый блок протокола и каждое дополнение попадают ровно один раз, дословно,
    в исходном порядке. Пустые строки — разделители и не хранятся.
    """
    from .parser import extract_blocks

    protocol_text = snapshot.get("protocol_text") or ""
    parts: list[str] = []
    frag: list[str] = []
    if protocol_text:
        for b in extract_blocks(protocol_text):
            parts.append(b.text.rstrip())
            parts.append("")
            frag.append(f"block:{b.index}")
    for sup in snapshot.get("supplements") or []:
        text = (sup.get("text") or "").strip()
        if text:
            parts.append(text)
            parts.append("")
    while parts and not parts[-1]:
        parts.pop()
    text = "\n".join(parts).rstrip() + "\n" if parts else ""
    meet = source_meeting_date(snapshot)
    name = f"protocol_source_{meet.replace('.', '') or 'unknown'}.txt"
    return FinalDoc(
        text=text,
        filename=name,
        is_long=len(text) > TG_TEXT_LIMIT,
        fragment_ids=tuple(frag),
        groups=tuple((p,) for p in parts),
    )


# ==== ручной протокол (ТЗ D4): самостоятельный документ по снимку на вызов ====
# Разделы документа — ТОЧНЫЕ строки (D4). Заголовок «Итоги собрания — дата».
REPORT_TITLE = "📋 Итоги собрания"
REPORT_TASKS_TITLE = "Задачи"
REPORT_AGENDA_TITLE = "Повестка и решения"
REPORT_DISCUSSIONS_TITLE = "Обсуждения"
REPORT_UNANSWERED_TITLE = "Без ответа"
REPORT_CLARIFY_TITLE = "Требует уточнения"

# Исходные состояния из протокола (ТЗ A2/D3): показываются ОТДЕЛЬНО от статуса,
# чтобы «модель увидела слово сделано» не выдавалось за подтверждение участника.
_REPORTED_STATE_LINE = {
    "reported_done": "В исходном протоколе отмечено как выполненное",
    "deferred": "В исходном протоколе отмечен перенос",
    "in_progress": "В исходном протоколе отмечено как в работе",
    "new": "В исходном протоколе — новая задача",
}
_DECISION_STATE_LINE = {
    "adopted": "В исходном протоколе — принято",
    "rejected": "В исходном протоколе — отклонено",
    "deferred": "В исходном протоколе — отложено",
    "open": "В исходном протоколе — остаётся открытым",
}


def _fmt_due(value: str | None) -> str:
    """Срок из ISO YYYY-MM-DD -> дд.мм.гггг (для читаемости в Telegram)."""
    if not value:
        return ""
    try:
        y, m, d = value.split("-")
        return f"{int(d):02d}.{int(m):02d}.{int(y):04d}"
    except (ValueError, AttributeError):
        return value


def _orig_state_lines(q: dict) -> list[str]:
    """Строки исходного состояния протокола (D3): отдельно от актуального статуса."""
    out: list[str] = []
    rep = q.get("reported_state")
    dec = q.get("decision_state")
    if rep and rep in _REPORTED_STATE_LINE:
        out.append(_REPORTED_STATE_LINE[rep])
    if dec and dec in _DECISION_STATE_LINE:
        out.append(_DECISION_STATE_LINE[dec])
    return out


def _report_state_line(snapshot: dict) -> str | None:
    """Явная пометка неполноты анализа (D4): partial/absent.

    Без неё документ выглядел бы как полный протокол, даже если часть пунктов
    не подтверждена или анализ не выполнялся вовсе.
    """
    state = (snapshot.get("analysis_state") or "").strip()
    if state == "partial":
        return "⚠️ Анализ выполнен частично: часть пунктов не подтверждена (см. «Требует уточнения»)."
    if state in ("", "none", "absent"):
        return "⚠️ Анализ протокола не выполнялся или не завершён — сведения ниже неполные."
    return None


def _report_task_group(q: dict, no: int, delivery: dict[int, dict], test_only: bool) -> list[str]:
    """Блок задачи (D4): номер, действие, ответственный, статус, ответ, срок."""
    icon, title = _status_of(q)
    lines = [f"{no}. {_short_heading(q.get('source_text') or '')}"]
    who = _name_of(q)
    lines.append(f"Ответственный: {who}" if who else "Ответственный: не определён")
    lines.append(f"Статус: {icon} {title}")
    comment = (q.get("comment") or "").strip()
    if comment:
        lines.append(f"Ответ: {comment}")
    elif (q.get("status") or Status.NO_ANSWER.value) == Status.NO_ANSWER.value:
        lines.append(f"Ответ: — {_answer_state(q, delivery, test_only)}")
    due = _fmt_due(q.get("due_date"))
    if due:
        lines.append(f"Срок: {due}")
    lines.extend(_orig_state_lines(q))
    return lines


def build_protocol_report(snapshot: dict) -> FinalDoc:
    """Собрать РУЧНОЙ протокол (ТЗ D4) из снимка на момент вызова команды.

    Не вызывает LLM и не меняет состояние сессии (D5). Дословный исходник в
    документ НЕ включается (C7: полный исходный протокол повторно не
    публикуется). Разделы: Итоги собрания, Задачи, Повестка и решения,
    Обсуждения, Без ответа, Требует уточнения.
    """
    questions = list(snapshot.get("questions") or [])
    delivery = {
        int(r["user_id"]): r
        for r in (snapshot.get("poll_delivery") or [])
        if r.get("user_id") is not None
    }
    test_only = bool(snapshot.get("test_only"))
    groups: list[list[str]] = []

    def group(lines: list[str]) -> None:
        groups.append(lines)

    rep = report_date(snapshot)
    heading = REPORT_TITLE + (f" — {rep}" if rep else "")
    head = [heading, ""]
    head.append(f"Дата формирования: {rep} (МСК)" if rep else "Дата формирования: не определена")
    meet = source_meeting_date(snapshot)
    if meet:
        head.append(f"Собрание: {meet}")
    head.append(f"Вопросов: {len(questions)}")
    note = _report_state_line(snapshot)
    if note:
        head.append(note)
    ver = int(snapshot.get("report_version") or 1)
    if ver > 1:
        # D5: обновлённая версия публикуется с явным номером и ссылкой на прежнюю.
        head.append(f"Версия документа: {ver}")
        prev = snapshot.get("report_prev_message_id")
        if prev:
            link = snapshot.get("report_prev_link") or f"сообщение №{prev}"
            head.append(f"Предыдущая версия: {link}")
    if snapshot.get("report_is_corrective"):
        head.append("Корректирующая публикация: сессия уже закрыта, оригинал не изменялся.")
    group(head)

    tasks = [q for q in questions if _section_of(q) == "tasks"]
    group([REPORT_TASKS_TITLE])
    if not tasks:
        group(["Задач нет."])
    else:
        for no, q in enumerate(tasks, start=1):
            group(_report_task_group(q, no, delivery, test_only))

    decisions = [q for q in questions if _section_of(q) == "decisions"]
    group([REPORT_AGENDA_TITLE])
    adopted = [
        q for q in decisions if (q.get("decision_state") or "") in ("adopted", "rejected")
    ]
    open_items = [q for q in decisions if q not in adopted]
    if not decisions:
        group(["Пунктов повестки нет."])
    else:
        group(["Принятые решения:"])
        if adopted:
            for no, q in enumerate(adopted, start=1):
                group(_report_task_group(q, no, delivery, test_only))
        else:
            group(["— нет."])
        group(["Открытые вопросы:"])
        if open_items:
            for no, q in enumerate(open_items, start=1):
                group(_report_task_group(q, no, delivery, test_only))
        else:
            group(["— нет."])

    discussions = [q for q in questions if _section_of(q) == "discussions"]
    group([REPORT_DISCUSSIONS_TITLE])
    if not discussions:
        group(["Обсуждений нет."])
    else:
        for no, q in enumerate(discussions, start=1):
            group(_report_task_group(q, no, delivery, test_only))

    # Без ответа (D4): ответственные, от которых сведения ещё не получены.
    silent: list[str] = []
    for q in questions:
        if q.get("comment"):
            continue
        if (q.get("status") or Status.NO_ANSWER.value) != Status.NO_ANSWER.value:
            continue
        nm = _name_of(q)
        if nm and nm not in silent:
            silent.append(nm)
    group([REPORT_UNANSWERED_TITLE])
    if silent:
        group(["Не получены сведения от: " + ", ".join(silent)])
    else:
        group(["Все ответственные прислали сведения."])

    # Требует уточнения (D4): только реальные ошибки, неопределённости и
    # неподтверждённые пункты — не «на всякий случай».
    clar: list[str] = []
    for item in snapshot.get("unverified_items") or []:
        quote = (item.get("title") or item.get("quote") or "").strip()
        reason = (item.get("reason") or "").strip()
        title = _short_heading(quote) if quote else "(без формулировки)"
        clar.append(f"Не подтверждён фрагмент: {title}" + (f" — {reason}" if reason else ""))
    for q in questions:
        if q.get("assignee_id") is None and (q.get("assignee_name") or q.get("owner_guess")):
            clar.append(f"Ответственный не зарегистрирован: {_name_of(q) or ''}".rstrip())
        if q.get("assignee_id") is None and not (q.get("assignee_name") or q.get("owner_guess")):
            clar.append(f"Ответственный не определён: {_short_heading(q.get('source_text') or '')}")
        notes = (q.get("llm_notes") or "").lower()
        if "неоднознач" in notes or "несколько" in notes:
            clar.append(f"Исполнитель неоднозначен: {_short_heading(q.get('source_text') or '')}")
    group([REPORT_CLARIFY_TITLE])
    if clar:
        for line in dict.fromkeys(clar):
            group([line])
    else:
        group(["Пунктов, требующих уточнения, нет."])

    text = "\n\n".join("\n".join(g) for g in groups).rstrip() + "\n"
    filename = f"manual_protocol_{((rep or '').replace('.', '') or 'unknown')}.txt"
    return FinalDoc(
        text=text,
        filename=filename,
        is_long=len(text) > TG_TEXT_LIMIT,
        groups=tuple(tuple(g) for g in groups),
    )


def preserve_check(snapshot: dict) -> tuple[bool, list[str]]:
    """Контроль: исходник сохраняет ВСЁ дословно, сводка покрывает вопросы.

    (1) Исходник содержит каждую непустую строку исходного протокола и
        дополнений ровно в том же количестве (дословность);
    (2) каждый блок протокола попадает в исходник ровно один раз (fragment_ids);
    (3) каждый вопрос попадает в сводку ровно один раз (по id).
    """
    from collections import Counter

    problems: list[str] = []
    source = build_source_document(snapshot)
    summary = build_final_document(snapshot)

    from .parser import extract_blocks

    protocol_text = snapshot.get("protocol_text") or ""
    expected: dict[str, int] = {f"block:{b.index}": 1 for b in extract_blocks(protocol_text)}
    seen = Counter(source.fragment_ids)
    for anchor in sorted(expected):
        if seen.get(anchor, 0) != 1:
            problems.append(
                f"фрагмент {anchor}: в исходнике {seen.get(anchor, 0)} раз(а), ожидается 1"
            )

    sources = [protocol_text]
    sources += [(sup.get("text") or "") for sup in (snapshot.get("supplements") or [])]
    src_lines: list[str] = []
    for text in sources:
        src_lines.extend(_norm_line(ln) for ln in text.splitlines() if ln.strip())
    src_counter = Counter(src_lines)
    src_doc_counter = Counter(_norm_line(ln) for ln in source.text.splitlines() if ln.strip())
    missing = src_counter - src_doc_counter
    for line, cnt in missing.items():
        problems.append(f"строка исходника потеряна ({cnt}x): {line[:80]!r}")

    questions = snapshot.get("questions") or []
    covered = 0
    for q in questions:
        if _short_heading(q.get("source_text") or "") in summary.text:
            covered += 1
    if questions and covered != len(questions):
        problems.append(f"в сводке отражено {covered} из {len(questions)} вопросов")

    return (not problems, problems)
