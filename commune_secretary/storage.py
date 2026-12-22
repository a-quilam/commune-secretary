"""SQLite-хранилище. Все изменения — транзакционные. Все метки времени — ISO UTC.

Принципы:
- один файл БД (WAL), одна запись соединения на процесс;
- идемпотентность: processed_updates и upsert-семантика ключевых таблиц;
- перезапуск безопасен: активная сессия и исходы восстанавливаются из БД.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .domain import (
    Category,
    ForwardEvent,
    Member,
    MembershipState,
    NameRequest,
    Question,
    RequestState,
    Session,
    SessionState,
    SourceMessage,
    Status,
    normalize_username,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS members (
    tg_user_id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL,
    username TEXT,
    name_variants TEXT NOT NULL DEFAULT '[]',
    is_group_member INTEGER NOT NULL DEFAULT 0,
    can_dm INTEGER NOT NULL DEFAULT 0,
    registered_at TEXT,
    updated_at TEXT,
    membership_state TEXT NOT NULL DEFAULT 'active'
);
-- Нормализованный username (lower, без @) — единый ключ поиска (ТЗ B5).
-- Индекс ускоряет поиск при /start, добавлении админом и привязке;
-- НЕ уникальный: разные реальные Telegram ID могут временно иметь один
-- username (смена владельца ника), и это не должно ломать запись (ТЗ B2/B5).
CREATE INDEX IF NOT EXISTS idx_members_username ON members (username);
CREATE TABLE IF NOT EXISTS processed_updates (
    update_id INTEGER PRIMARY KEY,
    processed_at TEXT NOT NULL
);
-- Надёжная очередь входящих обновлений (at-least-once):
-- Telegram-подтверждение (getUpdates offset) продвигается ТОЛЬКО после
-- успешной записи сюда. Обработка идёт из этой таблицы; незавершённые
-- строки переживают рестарт. Идентификатор обновления — PK: повтор
-- сервера не создаёт второй задачи.
CREATE TABLE IF NOT EXISTS update_queue (
    update_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | done | dead
    attempts INTEGER NOT NULL DEFAULT 0,
    ack_pending INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    received_at TEXT NOT NULL,
    processed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_update_queue_status ON update_queue (status);
-- Долговечная дедупликация callback_query.id. Запись НЕ означает успешного
-- применения действия: пока status='pending' (процесс убит после регистрации,
-- но до сохранения результата) повторная доставка обрабатывается заново; после
-- успешного применения статус переводится в 'done' и повтор НЕ меняет состояние.
CREATE TABLE IF NOT EXISTS processed_callbacks (
    callback_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
);
CREATE INDEX IF NOT EXISTS idx_processed_callbacks_at ON processed_callbacks (processed_at);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_start TEXT NOT NULL,
    cycle_end TEXT NOT NULL,
    state TEXT NOT NULL,
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    analysis_done INTEGER NOT NULL DEFAULT 0,
    snapshot_taken INTEGER NOT NULL DEFAULT 0,
    is_test INTEGER NOT NULL DEFAULT 0,
    published_at TEXT,
    closed_at TEXT,
    protocol_message_id INTEGER,
    protocol_chat_id INTEGER,
    llm_mode TEXT,
    personal_reminder_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS protocol_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    thread_id INTEGER,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    is_bot INTEGER NOT NULL DEFAULT 0,
    candidate_score REAL NOT NULL DEFAULT 0,
    edit_date TEXT,
    first_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_protocol_session ON protocol_messages (session_id);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    local_no INTEGER NOT NULL,
    source_anchor TEXT NOT NULL DEFAULT '',
    source_text TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'no_answer',
    assignee_id INTEGER,
    assignee_name TEXT,
    owner_guess TEXT,
    owner_confidence REAL,
    llm_notes TEXT,
    reported_state TEXT,
    decision_state TEXT,
    due_date TEXT,
    not_task INTEGER NOT NULL DEFAULT 0,
    comment TEXT,
    answered_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    forward_history TEXT NOT NULL DEFAULT '[]',
    name_request_id INTEGER,
    created_at TEXT NOT NULL,
    -- Идентичность при повторном анализе (ТЗ C6): id сообщения корпуса и
    -- проверенный диапазон цитаты в источнике. Одинаковый текст в РАЗНЫХ
    -- сообщениях — разные вопросы; без этих полей совпадение формулировки
    -- ошибочно схлопывало бы самостоятельные пункты.
    source_message_id TEXT,
    quote_start INTEGER,
    quote_end INTEGER
);
CREATE INDEX IF NOT EXISTS idx_questions_session ON questions (session_id);
CREATE INDEX IF NOT EXISTS idx_questions_assignee ON questions (session_id, assignee_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_questions_session_no ON questions (session_id, local_no);
CREATE TABLE IF NOT EXISTS ui_state (
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER,
    screen TEXT NOT NULL DEFAULT '{"s":"main"}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id)
);
CREATE TABLE IF NOT EXISTS poll_delivery (
    session_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending|sent|failed|no_dm
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    message_id INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, user_id)
);
CREATE TABLE IF NOT EXISTS snapshots (
    session_id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                      -- final_protocol | notice | reminder
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending|sent|failed
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    tg_chat_id INTEGER,
    tg_message_id INTEGER,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox (status);
CREATE TABLE IF NOT EXISTS event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS name_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    norm_name TEXT NOT NULL,
    raw_name TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    resolution_user_id INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE (session_id, norm_name)
);
CREATE INDEX IF NOT EXISTS idx_name_requests_session ON name_requests (session_id);
CREATE TABLE IF NOT EXISTS name_request_recipients (
    request_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    message_id INTEGER,
    state TEXT NOT NULL DEFAULT 'waiting',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (request_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_recipients_user ON name_request_recipients (user_id, state);
CREATE TABLE IF NOT EXISTS pending_usernames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    request_id INTEGER,
    norm_username TEXT NOT NULL,
    raw_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_usernames_username ON pending_usernames (norm_username);
-- Прогоны анализа (ТЗ A5): автоматический и ручной. Сырой ответ модели
-- сохраняется ДО валидации; в event_log полный корпус/сырой ответ НЕ пишутся.
CREATE TABLE IF NOT EXISTS analysis_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    trigger_kind TEXT NOT NULL,              -- automatic | manual
    trigger_update_id INTEGER,               -- уникальное событие команды (manual)
    corpus_hash TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    completed_at TEXT,
    state TEXT NOT NULL DEFAULT 'running',   -- running | complete | partial | failed
    model TEXT,
    raw_response TEXT,
    validation_report TEXT,
    error_code TEXT,
    usage_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_analysis_runs_session ON analysis_runs (session_id);
-- Реестр НЕПОДТВЕРЖДЁННЫХ пунктов анализа (ТЗ A6): цитата не подтверждена
-- дословно/однозначно. Такие пункты НЕ становятся вопросами (не назначаются,
-- не опрашиваются, не публикуются как факты), но сохраняются как
-- диагностический след с причиной; о них уведомляется суперадмин.
CREATE TABLE IF NOT EXISTS unverified_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    run_id INTEGER,
    source_message_id TEXT,
    quote TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    title TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_unverified_session ON unverified_items (session_id);
-- Ручные публикации протокола (ТЗ D5): одна сессия — одна запись; повтор с
-- изменившимся содержимым обновляет прежнее сообщение (edit) либо публикует
-- новую версию с номером и ссылкой на предыдущую.
CREATE TABLE IF NOT EXISTS protocol_reports (
    session_id INTEGER PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL DEFAULT '',
    chat_id INTEGER,
    message_id INTEGER,
    prev_message_id INTEGER,
    document TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
-- YouGile 0.2.0 pilot: аддитивные таблицы с отдельным namespace `yougile_*`.
-- Старые таблицы/колонки не изменяются; старый код совместим с ними.
CREATE TABLE IF NOT EXISTS yougile_cycles (
    cycle_date TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    plan_version INTEGER NOT NULL DEFAULT 1,
    plan_json TEXT,
    plan_checksum TEXT,
    plan_frozen_at TEXT,
    pre_snapshot_json TEXT,
    pre_snapshot_at TEXT,
    summary_snapshot TEXT,
    summary_frozen_at TEXT,
    protocol_text TEXT,
    protocol_rich_json TEXT,
    protocol_state TEXT NOT NULL DEFAULT '',
    protocol_meta TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS yougile_polls (
    cycle_date TEXT NOT NULL,
    tg_user_id INTEGER NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    items_json TEXT NOT NULL,
    message_id INTEGER,
    state TEXT NOT NULL DEFAULT 'prepared',
    focus_idx INTEGER NOT NULL DEFAULT 0,
    comment_focus INTEGER,
    comment_context_update_id INTEGER,
    refresh_pending INTEGER NOT NULL DEFAULT 0,
    send_started_at TEXT,
    delivered_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (cycle_date, tg_user_id, version)
);
CREATE TABLE IF NOT EXISTS yougile_answers (
    cycle_date TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    task_uuid TEXT NOT NULL,
    tg_user_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    comment TEXT,
    answered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_update_id INTEGER,
    status_update_id INTEGER,
    comment_update_id INTEGER,
    status_updated_at TEXT,
    PRIMARY KEY (cycle_date, plan_version, task_uuid, tg_user_id)
);
-- Единый журнал внешних действий: UNIQUE(action_key) + атомарный переход
-- prepared -> sending. Ключ не содержит версию рендера/алгоритма.
CREATE TABLE IF NOT EXISTS yougile_delivery (
    action_key TEXT PRIMARY KEY,
    cycle_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    tg_user_id INTEGER,
    state TEXT NOT NULL DEFAULT 'prepared',
    attempts INTEGER NOT NULL DEFAULT 0,
    not_before TEXT,
    message_id INTEGER,
    last_error TEXT,
    payload_hash TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT,
    owner_pid INTEGER,
    claimed_key TEXT
);
CREATE INDEX IF NOT EXISTS idx_yougile_delivery_cycle ON yougile_delivery (cycle_date, kind, state);
CREATE TABLE IF NOT EXISTS yougile_text_updates (
    cycle_date TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    tg_user_id INTEGER NOT NULL,
    update_id INTEGER NOT NULL,
    task_uuid TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (cycle_date, plan_version, tg_user_id, update_id)
);
-- Аддитивное хранение комментария до выбора статуса (0.2.1 §4).
CREATE TABLE IF NOT EXISTS yougile_task_comments (
    cycle_date TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    task_uuid TEXT NOT NULL,
    tg_user_id INTEGER NOT NULL,
    comment TEXT NOT NULL,
    comment_update_id INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (cycle_date, plan_version, task_uuid, tg_user_id)
);
-- История замороженных версий плана: старая версия не перезаписывается.
CREATE TABLE IF NOT EXISTS yougile_plan_versions (
    cycle_date TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    plan_json TEXT NOT NULL,
    checksum TEXT NOT NULL,
    frozen_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (cycle_date, plan_version)
);
-- Экран/состояние навигации для допущенных пользователей без доставленного
-- опроса (неудачная доставка, нулевой список) и для активного экрана-напоминания.
CREATE TABLE IF NOT EXISTS yougile_ui_screens (
    cycle_date TEXT NOT NULL,
    version INTEGER NOT NULL,
    tg_user_id INTEGER NOT NULL,
    message_id INTEGER,
    view_kind TEXT NOT NULL DEFAULT 'menu',
    view_index INTEGER NOT NULL DEFAULT 0,
    edit_revision INTEGER NOT NULL DEFAULT 0,
    comment_focus INTEGER,
    comment_context_update_id INTEGER,
    refresh_pending INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (cycle_date, version, tg_user_id)
);
-- 0.2.2: единственный канонический владелец интерактивного экрана в личке.
CREATE TABLE IF NOT EXISTS ui_ownership (
    user_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    message_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'legacy:main',
    generation INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
-- 0.2.2: компактное коллективное распознавание имён для контура YouGile.
CREATE TABLE IF NOT EXISTS yougile_whois_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_date TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    raw_name TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    resolution_user_id INTEGER,
    resolved_by INTEGER,
    source_version INTEGER,
    reconcile_state TEXT NOT NULL DEFAULT '',
    reconcile_version INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE (cycle_date, norm_name)
);
CREATE TABLE IF NOT EXISTS yougile_whois_recipients (
    request_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting',
    snapshot_json TEXT NOT NULL DEFAULT '[]',
    page INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'list',
    suggested_username TEXT,
    message_id INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (request_id, user_id)
);
CREATE TABLE IF NOT EXISTS member_decisions (
    target_user_id INTEGER PRIMARY KEY,
    decision TEXT NOT NULL,
    decided_by INTEGER,
    decided_at TEXT NOT NULL
);
"""


def utcnow_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r["name"] if isinstance(r, sqlite3.Row) else r[1] for r in rows}


def _norm_sig_text(value: str | None) -> str:
    return " ".join((value or "").lower().split())


def _range_key(
    source_message_id: str | None, quote_start: int | None, quote_end: int | None
) -> str | None:
    """Ключ ИСТОЧНИКА вопроса: id сообщения + проверенный диапазон цитаты."""
    if source_message_id is None or quote_start is None or quote_end is None:
        return None
    return f"r:{source_message_id}:{quote_start}:{quote_end}"


def _item_sig(category, owner: str | None) -> str:
    """Содержательная подпись: категория + ответственный (без fuzzy-матчинга)."""
    cat = getattr(category, "value", category) or ""
    return f"{cat}|{_norm_sig_text(owner)}"


def _quote_key(
    source_text: str | None,
    source_anchor: str | None,
    source_message_id: str | None = None,
    quote_start: int | None = None,
    quote_end: int | None = None,
    category=None,
    owner: str | None = None,
) -> str:
    """Ключ идентичности вопроса при ПОВТОРНОМ анализе (ТЗ C6).

    Совпадения ТЕКСТА цитаты НЕДОСТАТОЧНО для отождествления: одинаковый текст
    может быть в разных сообщениях, а два самостоятельных поручения — иметь один
    общий абзац. Поэтому ключ строится по (id сообщения + проверенный диапазон
    цитаты в источнике) и содержательной подписи (категория + ответственный).
    Если диапазон неизвестен (старая запись/прямая вставка без верификации),
    ключ деградирует до нормализованного текста/якоря.
    """
    rng = _range_key(source_message_id, quote_start, quote_end)
    sig = _item_sig(category, owner)
    if rng is not None:
        return f"{rng}|{sig}"
    norm = " ".join((source_text or "").split())
    if norm:
        return f"q:{norm}|{sig}"
    anchor = (source_anchor or "").strip()
    return f"a:{anchor}|{sig}" if anchor else ""


# Единая вставка строки вопроса: используется и первичным анализом, и повторным.
_INSERT_QUESTION_SQL = """INSERT INTO questions(session_id, local_no, source_anchor,
        source_text, category, assignee_id, assignee_name, owner_guess, owner_confidence,
        llm_notes, reported_state, decision_state, due_date, status, created_at,
        source_message_id, quote_start, quote_end)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def _question_row_params(session_id: int, local_no: int, r: dict, created_at: str) -> tuple:
    """Параметры INSERT строки вопроса из словаря анализа (единый путь)."""
    category = r["category"]
    if isinstance(category, Category):
        category = category.value
    status = r.get("status") or Status.NO_ANSWER
    if isinstance(status, Status):
        status = status.value
    return (
        session_id,
        int(local_no),
        r.get("source_anchor") or "",
        r["source_text"],
        str(category),
        r.get("assignee_id"),
        r.get("assignee_name"),
        r.get("owner_guess"),
        r.get("owner_confidence"),
        r.get("llm_notes"),
        r.get("reported_state"),
        r.get("decision_state"),
        r.get("due_date"),
        str(status),
        created_at,
        r.get("source_message_id"),
        r.get("quote_start"),
        r.get("quote_end"),
    )


# Идемпотентные миграции для баз, созданных прежними версиями схемы.
# Формат: (таблица, колонка, DDL-определение). Добавление колонки через
# ALTER TABLE ... ADD COLUMN безопасно повторять под проверкой наличия.
_MIGRATIONS: list[tuple[str, str, str]] = [
    ("sessions", "is_test", "INTEGER NOT NULL DEFAULT 0"),
    ("members", "membership_state", "TEXT NOT NULL DEFAULT 'active'"),
    ("sessions", "personal_reminder_sent", "INTEGER NOT NULL DEFAULT 0"),
    ("questions", "name_request_id", "INTEGER"),
    ("questions", "reported_state", "TEXT"),
    ("questions", "decision_state", "TEXT"),
    ("questions", "due_date", "TEXT"),
    ("questions", "source_message_id", "TEXT"),
    ("questions", "quote_start", "INTEGER"),
    ("questions", "quote_end", "INTEGER"),
    ("processed_callbacks", "status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("update_queue", "ack_pending", "INTEGER NOT NULL DEFAULT 0"),
    ("yougile_polls", "refresh_pending", "INTEGER NOT NULL DEFAULT 0"),
    ("yougile_polls", "send_started_at", "TEXT"),
    ("yougile_polls", "comment_focus", "INTEGER"),
    ("yougile_polls", "comment_context_update_id", "INTEGER"),
    ("yougile_polls", "view_kind", "TEXT NOT NULL DEFAULT 'task'"),
    ("yougile_polls", "edit_revision", "INTEGER NOT NULL DEFAULT 0"),
    ("yougile_polls", "active_message_id", "INTEGER"),
    ("yougile_ui_screens", "refresh_pending", "INTEGER NOT NULL DEFAULT 0"),
    ("yougile_answers", "source_update_id", "INTEGER"),
    ("yougile_answers", "status_update_id", "INTEGER"),
    ("yougile_answers", "comment_update_id", "INTEGER"),
    ("yougile_answers", "status_updated_at", "TEXT"),
    ("yougile_delivery", "owner_pid", "INTEGER"),
    ("yougile_delivery", "claimed_key", "TEXT"),
    ("yougile_whois_requests", "reopen_round", "INTEGER NOT NULL DEFAULT 0"),
    ("yougile_whois_requests", "resolution_added_alias", "TEXT"),
    ("yougile_whois_requests", "revoked_norm", "TEXT NOT NULL DEFAULT ''"),
    ("yougile_whois_requests", "revoked_uid", "INTEGER"),
]


_ACTION_VERSION_RE = re.compile(r":v\d+$")


def _legacy_poll_version(conn: sqlite3.Connection, action: sqlite3.Row) -> int | None:
    """Ключ v1 штатный. Для более старых БД ищем опрос на момент действия."""
    polls = conn.execute(
        "SELECT p.*, c.plan_version FROM yougile_polls p JOIN yougile_cycles c"
        " ON c.cycle_date=p.cycle_date WHERE p.cycle_date=? AND p.tg_user_id=?"
        " ORDER BY p.version",
        (action["cycle_date"], action["tg_user_id"]),
    ).fetchall()
    if not polls or polls[0]["version"] == 1:
        return None
    try:
        at = parse_iso(action["sent_at"] or action["updated_at"] or action["created_at"])
        candidates = [
            p for p in polls if p["version"] <= p["plan_version"]
            and parse_iso(p["created_at"]) <= at
        ]
    except (TypeError, ValueError):
        return None
    if action["kind"] == "survey" and action["message_id"] is not None:
        for poll in candidates:
            if poll["message_id"] == action["message_id"]:
                return poll["version"]
    return candidates[-1]["version"] if candidates else None


def _bridge_legacy_senders(conn: sqlite3.Connection) -> None:
    """До конца отправки старый процесс должен видеть исходный первичный ключ.

    Он завершает попытку собственным SQL, без знания claimed_key. В той же
    транзакции переносим результат в версионную строку и опрос, затем удаляем
    временную копию. Новый владелец и recovery могут завершить сразу по :vN.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_yougile_claimed_key ON yougile_delivery(claimed_key)"
        " WHERE claimed_key IS NOT NULL"
    )
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS yougile_finish_legacy_send
        AFTER UPDATE OF state ON yougile_delivery
        WHEN OLD.state='sending' AND NEW.state<>'sending' AND
             (OLD.claimed_key IS NOT NULL OR EXISTS (
                 SELECT 1 FROM yougile_delivery WHERE claimed_key=OLD.action_key
             ))
        BEGIN
            UPDATE yougile_polls SET state=NEW.state, updated_at=NEW.updated_at,
                message_id=COALESCE(NEW.message_id,message_id),
                delivered_at=COALESCE(NEW.sent_at,delivered_at)
            WHERE OLD.kind='survey' AND cycle_date=OLD.cycle_date
              AND tg_user_id=OLD.tg_user_id AND state IN ('prepared','sending')
              AND OLD.action_key || ':v' || version IN (
                  SELECT action_key FROM yougile_delivery WHERE claimed_key=OLD.action_key
              );
            UPDATE yougile_delivery SET state=NEW.state, updated_at=NEW.updated_at,
                message_id=NEW.message_id, sent_at=NEW.sent_at, last_error=NEW.last_error,
                not_before=CASE WHEN NEW.not_before IS NULL OR
                    julianday(not_before)>julianday(NEW.not_before)
                    THEN not_before ELSE NEW.not_before END,
                owner_pid=NULL, claimed_key=NULL
            WHERE claimed_key=OLD.action_key AND state='sending';
            DELETE FROM yougile_delivery
            WHERE action_key=COALESCE(OLD.claimed_key, OLD.action_key);
        END
    """)
    conn.execute("""
        INSERT OR IGNORE INTO yougile_delivery
            (action_key,cycle_date,kind,tg_user_id,state,attempts,not_before,message_id,
             last_error,payload_hash,created_at,updated_at,sent_at,owner_pid)
        SELECT claimed_key,cycle_date,kind,tg_user_id,state,attempts,not_before,message_id,
               last_error,payload_hash,created_at,updated_at,sent_at,owner_pid
        FROM yougile_delivery WHERE state='sending' AND claimed_key IS NOT NULL
    """)


def _migrate_yougile_legacy_action_keys(conn: sqlite3.Connection) -> None:
    """Перенести старые неверсионированные ключи survey/reminder в :vN.

    До версионирования ключи опросов и напоминаний всех версий плана
    совпадали. H11: без конфликта строка переименовывается на месте без
    потери delivered/delivery_unknown, message_id, not_before, attempts,
    sending/claim (owner_pid) и связи с версией. При конфликте ключей
    безопаснее сохранить неопределённость (delivery_unknown), чем создать
    повод для повторной отправки; delivered остаётся delivered.
    """
    rank = {"prepared": 1, "sending": 2, "delivery_unknown": 3,
            "not_delivered": 4, "delivered": 5}
    rows = conn.execute(
        "SELECT * FROM yougile_delivery WHERE kind IN ('survey','reminder')"
        " AND tg_user_id IS NOT NULL AND action_key NOT IN"
        " (SELECT claimed_key FROM yougile_delivery WHERE claimed_key IS NOT NULL)"
    ).fetchall()
    for row in rows:
        akey = str(row["action_key"])
        kind = str(row["kind"])
        tid = int(row["tg_user_id"])
        if _ACTION_VERSION_RE.search(akey) is not None:
            continue  # уже версионированный ключ
        suffix = f":{kind}:{tid}"
        if not akey.endswith(suffix):
            continue
        ver = _legacy_poll_version(conn, row)
        if ver is None:
            continue
        new_key = akey + f":v{ver}"
        existing = conn.execute(
            "SELECT * FROM yougile_delivery WHERE action_key=?", (new_key,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "UPDATE yougile_delivery SET action_key=?,"
                " claimed_key=CASE WHEN state='sending' THEN action_key END WHERE action_key=?",
                (new_key, akey),
            )
            continue
        old_state = str(row["state"])
        new_state = str(existing["state"])
        if "delivered" in (old_state, new_state):
            sources = [r for r, st in ((existing, new_state), (row, old_state))
                       if st == "delivered"]
            src = sources[0]
            state = "delivered"
            message_id = next((s["message_id"] for s in sources
                               if s["message_id"] is not None), None)
            sent_at = next((s["sent_at"] for s in sources if s["sent_at"]), None)
        elif {old_state, new_state} == {"sending", "prepared"}:
            src = row if old_state == "sending" else existing
            state = "sending"
            message_id = src["message_id"]
            sent_at = src["sent_at"]
        elif old_state in ("sending", "delivery_unknown") or new_state in (
            "sending", "delivery_unknown"
        ):
            src = row if rank.get(old_state, 0) > rank.get(new_state, 0) else existing
            state = "delivery_unknown"
            message_id = existing["message_id"] if existing["message_id"] is not None else row["message_id"]
            sent_at = existing["sent_at"] or row["sent_at"]
        else:
            advanced = row if rank.get(old_state, 0) > rank.get(new_state, 0) else existing
            src = advanced
            state = str(advanced["state"])
            message_id = advanced["message_id"]
            sent_at = advanced["sent_at"]
        attempts = max(int(row["attempts"] or 0), int(existing["attempts"] or 0))
        not_before = max(
            (v for v in (existing["not_before"], row["not_before"]) if v),
            key=parse_iso, default=None,
        )
        last_error = existing["last_error"] or row["last_error"]
        payload_hash = (src["payload_hash"] if src is not None else None) or existing["payload_hash"]
        updated_at = existing["updated_at"] or row["updated_at"]
        owner_pid = src["owner_pid"] if state == "sending" else None
        claimed_key = akey if state == "sending" and src is row else None
        conn.execute(
            "UPDATE yougile_delivery SET state=?, attempts=?, not_before=?,"
            " message_id=?, last_error=?, payload_hash=?, updated_at=?,"
            " sent_at=?, owner_pid=?, claimed_key=?, tg_user_id=? WHERE action_key=?",
            (state, attempts, not_before, message_id, last_error, payload_hash,
             updated_at, sent_at, owner_pid, claimed_key, tid, new_key),
        )
        conn.execute("DELETE FROM yougile_delivery WHERE action_key=?", (akey,))


def _migrate(conn: sqlite3.Connection) -> None:
    """Довести старую базу до текущей схемы. Идемпотентно, данные сохраняются.

    Сначала создаёт недостающие таблицы (executescript в connect), затем
    добавляет недостающие колонки. Резервная копия делается вызывающим кодом
    (main -> backup_db) до открытия базы.
    """
    for table, column, ddl in _MIGRATIONS:
        cols = _table_columns(conn, table)
        if cols and column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            if (table, column) == ("processed_callbacks", "status"):
                # Старые записи прежней схемы означали лишь «нажатие принято»
                # (дедуп по факту регистрации), НЕ «действие применено»: при
                # краше между INSERT и сохранением результата эффект мог быть
                # потерян. Поэтому помечаем их 'pending' — повторная доставка
                # безопасна (версия вопроса/ID экрана делают повтор no-op),
                # а риск «молча потерянного действия» исключён.
                conn.execute("UPDATE processed_callbacks SET status='pending'")
    # Проверка уже сохранённого текста не зависит от текущего цикла и версии.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_yougile_text_update"
        " ON yougile_text_updates(update_id, tg_user_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_yougile_comment_update"
        " ON yougile_answers(comment_update_id, tg_user_id) WHERE comment_update_id IS NOT NULL"
    )
    # Миграция старого общего source_update_id. В старых схемах он мог
    # относиться либо к статусу (комментария нет), либо к комментарию.
    # H01/H02: без комментария это достоверный статусный ID; с комментарием —
    # комментарийный. comment_update_id без текста не храним. Время статуса:
    # updated_at только если последним было статусное событие (или комментария
    # нет); иначе исторически достоверный fallback answered_at.
    # Разнести общий ID один раз и погасить его в той же транзакции.
    # Более поздний самостоятельный comment_update_id не меняет смысл
    # уже восстановленного status_update_id.
    conn.execute(
        "UPDATE yougile_answers SET"
        " status_update_id=CASE"
        " WHEN comment IS NULL OR TRIM(comment)='' THEN COALESCE(status_update_id,source_update_id)"
        " WHEN status_update_id=source_update_id"
        " AND (comment_update_id IS NULL OR comment_update_id=source_update_id) THEN NULL"
        " ELSE status_update_id END,"
        " comment_update_id=CASE WHEN TRIM(comment)<>''"
        " THEN COALESCE(comment_update_id,source_update_id) END,"
        " source_update_id=NULL WHERE source_update_id IS NOT NULL"
    )
    conn.execute(
        "UPDATE yougile_answers SET comment_update_id=NULL WHERE comment_update_id IS NOT NULL"
        " AND (comment IS NULL OR TRIM(comment)='')"
    )
    conn.execute(
        "UPDATE yougile_answers SET status_updated_at=CASE"
        " WHEN comment IS NULL OR TRIM(comment)='' OR comment_update_id<=status_update_id"
        " THEN updated_at ELSE answered_at END"
        " WHERE status_updated_at IS NULL OR (status_update_id IS NULL"
        " AND (comment IS NULL OR TRIM(comment)='') AND status_updated_at=answered_at"
        " AND updated_at>answered_at)"
    )
    # Инвалидация унаследованного ожидания комментария без номера события и
    # «эпоха» контекста по максимальному уже полученному update_id: старые
    # pending-кнопки/тексты из очереди не вооружат комментарий после обновления.
    pcols = _table_columns(conn, "yougile_polls")
    marker = conn.execute(
        "SELECT 1 FROM meta WHERE key='yougile_comment_epoch_migrated'"
    ).fetchone()
    if marker is None and {"comment_focus", "comment_context_update_id"} <= pcols:
        row = conn.execute("SELECT COALESCE(MAX(update_id), 0) AS m FROM update_queue").fetchone()
        epoch = int(row["m"]) if row is not None and row["m"] is not None else 0
        if epoch > 0:
            conn.execute(
                "UPDATE yougile_polls SET comment_focus=NULL"
                " WHERE comment_focus IS NOT NULL AND"
                " (comment_context_update_id IS NULL OR comment_context_update_id < ?)",
                (epoch,),
            )
            conn.execute(
                "UPDATE yougile_polls SET comment_context_update_id=?"
                " WHERE comment_context_update_id IS NULL OR comment_context_update_id < ?",
                (epoch, epoch),
            )
        else:
            conn.execute(
                "UPDATE yougile_polls SET comment_focus=NULL"
                " WHERE comment_focus IS NOT NULL AND comment_context_update_id IS NULL"
            )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('yougile_comment_epoch_migrated','1')"
        )
    _migrate_yougile_legacy_action_keys(conn)
    _bridge_legacy_senders(conn)
    # Фиксируем миграцию ДО необязательной нормализации участников: её rollback
    # не должен возвращать унаследованное опасное состояние.
    conn.commit()
    # Нормализация уже сохранённых username и дедупликация участников (ТЗ
    # B1/B4/B5) выполняются в ОДНОЙ неявной транзакции соединения: при сбое —
    # откат целиком (иначе БД осталась бы частично нормализованной, а ошибка
    # проглочена). Оба шага идемпотентны: повторный запуск ничего не меняет.
    try:
        _normalize_stored_usernames(conn)
        n = migrate_duplicate_members(conn)
        if n:
            conn.execute(
                "INSERT INTO event_log(at, kind, detail) VALUES(?,?,?)",
                (utcnow_iso(), "members_dedup_migrated", f"merged={n}"),
            )
        conn.commit()
    except sqlite3.Error:
        # диагностика не должна ломать запуск: миграцию повторит следующий connect
        conn.rollback()


def backup_db(path: str | Path) -> Path | None:
    """Резервная копия БД перед миграцией: <имя>.backup-YYYYmmddHHMMSS.db.

    Возвращает путь копии или None, если базы ещё нет (копировать нечего).
    Использует sqlite3 backup API — консистентный снимок при открытом WAL.
    """
    p = Path(path)
    if not p.exists():
        return None
    from datetime import UTC
    from datetime import datetime as _dt

    stamp = _dt.now(tz=UTC).strftime("%Y%m%d%H%M%S")
    dest = p.with_name(f"{p.name}.backup-{stamp}.db")
    seq = 0
    while dest.exists():  # две копии за одну секунду: не затираем первую
        seq += 1
        dest = p.with_name(f"{p.name}.backup-{stamp}-{seq}.db")
    src = sqlite3.connect(p, timeout=30)
    try:
        dst = sqlite3.connect(dest, timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return dest


def connect(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    if p.parent and str(p.parent) not in ("", "."):
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


def _norm_name(s: str) -> str:
    """Нормализация имени для UNIQUE(session_id, norm_name): strip, lower, ё->е.

    Защитная нормализация на уровне хранения: даже если вызывающий передал
    необработанное имя, повтор того же имени в сессии не создаст дубль (§29.5).
    """
    return s.strip().lower().replace("ё", "е")


def _normalize_stored_usernames(conn: sqlite3.Connection) -> int:
    """Привести сохранённые username к единому нормализованному виду (ТЗ B1/B5).

    Старая база могла хранить «@Name»/«Name». Идемпотентно: обновляются ТОЛЬКО
    действительно изменяющиеся строки, повторный запуск ничего не меняет.
    """
    rows = conn.execute(
        "SELECT tg_user_id, username FROM members WHERE username IS NOT NULL AND username != ''"
    ).fetchall()
    changed = 0
    for r in rows:
        raw = r["username"]
        norm = normalize_username(raw)
        if norm and norm != raw:
            conn.execute(
                "UPDATE members SET username=? WHERE tg_user_id=?",
                (norm, int(r["tg_user_id"])),
            )
            changed += 1
    return changed


def migrate_duplicate_members(conn: sqlite3.Connection) -> int:
    """Автоматическая идемпотентная миграция дублей участников по username (ТЗ B4).

    Правила:
    1. Есть РЕАЛЬНЫЙ Telegram ID (tg_user_id > 0) с нормализованным username и
       рядом синтетические отрицательные «дубли» с тем же username → реальная
       запись главная; из отрицательных переносим только безопасные данные
       (display_name, name_variants, can_dm=1, если у реальной он был 0) и
       удаляем их.
    2. Остались ТОЛЬКО отрицательные дубли с одним username → оставляем самую
       раннюю (по registered_at/rowid), удаляем прочие, переносим безопасные
       данные в оставшуюся.
    3. Несколько РЕАЛЬНЫХ ID с одним username → НЕ сливаем, права не переносим:
       оставляем как есть (конфликт — диагностируется админом, ТЗ B2/B4).
    Разговорные данные (status ответов, назначения вопросов и т.п.) не теряются:
    вопросы/запросы ссылаются на tg_user_id, а реальная запись не удаляется;
    при удалении отрицательных дублей ссылки перенаправляются на оставшуюся
    запись. Повторный вызов состояние не меняет (идемпотентность).
    """
    changed = 0
    rows = conn.execute(
        "SELECT tg_user_id, username, display_name, name_variants, can_dm, "
        "registered_at, membership_state FROM members WHERE username IS NOT NULL AND username != ''"
    ).fetchall()
    groups: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        # Единый нормализатор username (ТЗ B1/B5) — НЕ `_norm_name` (это
        # нормализатор имён, с «ё»->«е»): username сравниваются канонически.
        norm = normalize_username(r["username"])
        if not norm:
            continue
        groups.setdefault(norm, []).append(r)
    for members in groups.values():
        if len(members) < 2:
            continue
        real = [m for m in members if int(m["tg_user_id"]) > 0]
        synth = [m for m in members if int(m["tg_user_id"]) < 0]
        if len(real) >= 2:
            continue  # конфликт реальных аккаунтов — не сливаем (ТЗ B2)
        if len(real) == 1 and synth:
            keeper = real[0]
            drop = synth
        elif not real and len(synth) > 1:
            ordered = sorted(
                synth, key=lambda m: (str(m["registered_at"] or ""), int(m["tg_user_id"]))
            )
            keeper = ordered[0]
            drop = ordered[1:]
        else:
            continue
        for d in drop:
            _merge_member_data(conn, keeper, d)
            _redirect_member_refs(conn, int(d["tg_user_id"]), int(keeper["tg_user_id"]))
            conn.execute(
                "UPDATE members SET username=NULL WHERE tg_user_id=?", (int(d["tg_user_id"]),)
            )
            conn.execute("DELETE FROM members WHERE tg_user_id=?", (int(d["tg_user_id"]),))
            changed += 1
        # Права админа: реальная запись была PENDING, но админ уже добавил
        # человека по username (синтетический дубль) — это и есть допуск (ТЗ B4).
        # ARCHIVED не реактивируем (ТЗ B3/B4).
        if real and synth and keeper["membership_state"] == MembershipState.PENDING.value:
            conn.execute(
                "UPDATE members SET membership_state=? WHERE tg_user_id=?",
                (MembershipState.ACTIVE.value, int(keeper["tg_user_id"])),
            )
    return changed


def _redirect_member_refs(conn: sqlite3.Connection, old_id: int, new_id: int) -> None:
    """Перенаправить ссылки на удаляемый дубль (перед удалением, ТЗ B4)."""
    conn.execute("UPDATE questions SET assignee_id=? WHERE assignee_id=?", (new_id, old_id))
    conn.execute(
        "UPDATE name_requests SET resolution_user_id=? WHERE resolution_user_id=?",
        (new_id, old_id),
    )


def _merge_member_data(conn: sqlite3.Connection, keeper: sqlite3.Row, drop: sqlite3.Row) -> None:
    """Перенести БЕЗОПАСНЫЕ данные из drop в keeper (не перетирая состояние)."""
    kid = int(keeper["tg_user_id"])
    # name_variants: объединяем без потерь
    try:
        kv = json.loads(keeper["name_variants"] or "[]")
        dv = json.loads(drop["name_variants"] or "[]")
    except (TypeError, ValueError):
        kv, dv = [], []
    merged = list(dict.fromkeys([*kv, *dv, keeper["display_name"], drop["display_name"]]))
    merged = [v for v in merged if v]
    # can_dm: 1 не понижаем
    can_dm = 1 if (int(keeper["can_dm"]) or int(drop["can_dm"])) else 0
    conn.execute(
        "UPDATE members SET name_variants=?, can_dm=? WHERE tg_user_id=?",
        (json.dumps(merged, ensure_ascii=False), can_dm, kid),
    )


class Tx:
    """Контекст транзакции с BEGIN IMMEDIATE (запись) или deferred (чтение)."""

    def __init__(self, conn: sqlite3.Connection, write: bool = True):
        self.conn = conn
        self.write = write

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE" if self.write else "BEGIN")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()


class Repo:
    """Хранилище доменных объектов. Хранит данные, не содержит бизнес-логики расписания."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.tx = lambda write=True: Tx(conn, write)

    # ==== meta ====
    def meta_get(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def meta_set(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ==== processed updates (идемпотентность) ====
    def claim_update(self, update_id: int) -> bool:
        """True, если update ещё не обрабатывался. Идемпотентность повторной доставки."""
        with self.tx() as c:
            try:
                c.execute(
                    "INSERT INTO processed_updates(update_id, processed_at) VALUES(?,?)",
                    (update_id, utcnow_iso()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def unclaim_update(self, update_id: int) -> None:
        """Снять claim после сбоя обработки, чтобы update мог быть повторён."""
        with self.tx() as c:
            c.execute("DELETE FROM processed_updates WHERE update_id=?", (update_id,))

    def purge_processed_updates(self, keep: int = 5000) -> int:
        """Обрезать журнал идемпотентности updates (ограничение роста данных).

        processed_updates растёт на каждое принятое событие; без обрезки за
        месяцы работы таблица становится большой. Оставляем последние keep
        записей: обновления старше уже не могут быть доставлены Telegram'ом
        (offset давно ушёл вперёд), идемпотентность свежих сохраняется.
        """
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM processed_updates WHERE update_id NOT IN "
                "(SELECT update_id FROM processed_updates ORDER BY processed_at DESC LIMIT ?)",
                (keep,),
            )
            return cur.rowcount

    # ==== идемпотентность callback_query (долговечная, crash-safe) ====
    def claim_callback(self, callback_id: str | None) -> bool:
        """Зарегистрировать НАЧАЛО обработки нажатия; True — обрабатывать можно.

        Разделение «получено» и «применено» — суть crash-safety:
        - INSERT со статусом 'pending' фиксирует, что событие принято;
        - True возвращается, если записи ещё не было ИЛИ предыдущая осталась
          'pending' (процесс убит после регистрации, но до подтверждения) —
          такая обработка должна быть ВОССТАНОВЛЕНА, а не отброшена;
        - False — если запись уже 'done': действие успешно применено, повторная
          доставка НЕ должна менять состояние второй раз.

        None — нет id нажатия: считаем новой (дедуп невозможен).
        """
        if not callback_id:
            return True
        with self.tx() as c:
            row = c.execute(
                "SELECT status FROM processed_callbacks WHERE callback_id=?",
                (callback_id,),
            ).fetchone()
            if row is not None and row["status"] == "done":
                return False
            if row is None:
                c.execute(
                    "INSERT INTO processed_callbacks(callback_id, processed_at, status) "
                    "VALUES(?,?, 'pending')",
                    (callback_id, utcnow_iso()),
                )
            else:
                # осталась 'pending' с прошлого запуска — восстановление:
                # обновляем время, повторное применение разрешено
                c.execute(
                    "UPDATE processed_callbacks SET processed_at=? WHERE callback_id=?",
                    (utcnow_iso(), callback_id),
                )
            return True

    def finish_callback(self, callback_id: str | None) -> None:
        """Отметить нажатие успешно применённым ('done'): повтор не мутирует.

        Вызывается ТОЛЬКО после того, как эффекты действия сохранены (экран,
        статус вопроса и т.п.). Если процесс умрёт до этого вызова, запись
        останется 'pending' и обработка будет восстановлена после рестарта.
        """
        if not callback_id:
            return
        with self.tx() as c:
            c.execute(
                "UPDATE processed_callbacks SET status='done', processed_at=? WHERE callback_id=?",
                (utcnow_iso(), callback_id),
            )

    def release_callback(self, callback_id: str | None) -> None:
        """Снять регистрацию нажатия после СБОЯ: ничего не применено, повтор нужен.

        Удаляет запись, чтобы упавшее на середине действие не считалось
        выполненным и было безопасно повторено (эффекты идемпотентны по версии
        вопроса/ID экрана).
        """
        if not callback_id:
            return
        with self.tx() as c:
            c.execute("DELETE FROM processed_callbacks WHERE callback_id=?", (callback_id,))

    def purge_processed_callbacks(self, keep: int = 5000) -> int:
        """Обрезать журнал нажатий, НЕ трогая незавершённые ('pending').

        Удаляются только 'done' записи (защита от роста данных). 'pending'
        означает «обработка не подтверждена» (возможное восстановление после
        краха) — такие записи сохраняются и не вычищаются по возрасту.
        """
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM processed_callbacks WHERE status='done' AND callback_id NOT IN "
                "(SELECT callback_id FROM processed_callbacks WHERE status='done' "
                " ORDER BY processed_at DESC LIMIT ?)",
                (keep,),
            )
            return cur.rowcount

    # ==== надёжная очередь входящих обновлений (at-least-once) ====
    def enqueue_update(self, update_id: int, payload: str, *, received_at: datetime | None = None) -> bool:
        """Сохранить обновление ДО продвижения Telegram offset.

        Идемпотентно: повторная доставка того же update_id не создаёт вторую
        задачу (INSERT ... ON CONFLICT DO NOTHING). True — строка новая,
        False — уже была (повтор сервера). Существующая строка НЕ сбрасывается:
        её статус (done/dead/pending) и число попыток сохраняются.
        """
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO update_queue(update_id, payload, status, received_at) "
                "VALUES(?,?,'pending',?) ON CONFLICT(update_id) DO NOTHING",
                (update_id, payload, iso(received_at) or utcnow_iso()),
            )
            return cur.rowcount > 0

    def record_dead_update(self, update_id: int, reason: str) -> None:
        """Отвергнуть обновление терминально, БЕЗ хранения полного payload.

        Используется для заведомо неприемлемых событий (слишком большой update):
        в очереди остаётся только id, статус 'dead' и короткая причина. Такая
        строка не выбирается list_pending_updates (обработки/повтора нет) и не
        блокирует последующие события. Идемпотентно: повтор сервера не создаёт
        вторую запись.
        """
        with self.tx() as c:
            c.execute(
                "INSERT INTO update_queue(update_id, payload, status, attempts, "
                "last_error, received_at, processed_at) "
                "VALUES(?, ?, 'dead', 0, ?, ?, ?) ON CONFLICT(update_id) DO NOTHING",
                (update_id, "", (reason or "")[:500], utcnow_iso(), utcnow_iso()),
            )

    def get_update_row(self, update_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM update_queue WHERE update_id=?", (update_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_pending_updates(self, limit: int = 500, after_id: int | None = None) -> list[dict]:
        """Незавершённые обновления в порядке поступления (для догона после рестарта).

        ``after_id`` — курсор пагинации: возвращаются строки с update_id > after_id,
        чтобы догон не ограничивался первыми 500 событиями.
        """
        if after_id is None:
            rows = self.conn.execute(
                "SELECT * FROM update_queue WHERE status='pending' ORDER BY update_id LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM update_queue WHERE status='pending' AND update_id > ?"
                " ORDER BY update_id LIMIT ?",
                (after_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def finish_update(self, update_id: int) -> None:
        """Пометить обновление обработанным (эффекты уже идемпотентно применены)."""
        with self.tx() as c:
            c.execute(
                "UPDATE update_queue SET status='done', ack_pending=0, processed_at=? WHERE update_id=?",
                (utcnow_iso(), update_id),
            )

    def fail_update(
        self, update_id: int, error: str, max_attempts: int, *, ack_pending: bool = False
    ) -> str:
        """Зафиксировать неудачу: attempts++, при исчерпании — терминальный 'dead'.

        Возвращает итоговый статус ('pending' | 'dead'). Терминальный статус
        защищает от бесконечного повтора некорректного события: оно больше не
        выбирается list_pending_updates и не блокирует обработку остальных.
        """
        with self.tx() as c:
            row = c.execute(
                "SELECT attempts FROM update_queue WHERE update_id=?", (update_id,)
            ).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            status = "dead" if attempts >= max_attempts else "pending"
            c.execute(
                "UPDATE update_queue SET attempts=?, status=?, last_error=?, processed_at=?, ack_pending=? "
                "WHERE update_id=?",
                (
                    attempts,
                    status,
                    (error or "")[:500],
                    utcnow_iso() if status == "dead" else None,
                    int(ack_pending),
                    update_id,
                ),
            )
            return status

    def purge_done_updates(self, keep: int = 2000) -> int:
        """Удалить старые завершённые/мёртвые строки очереди (ограничение роста)."""
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM update_queue WHERE status IN ('done','dead') AND update_id NOT IN "
                "(SELECT update_id FROM update_queue WHERE status IN ('done','dead') "
                " ORDER BY update_id DESC LIMIT ?)",
                (keep,),
            )
            return cur.rowcount

    # ==== участники ====
    def upsert_member(self, m: Member, at: datetime) -> None:
        """Вставить/обновить участника.

        При ON CONFLICT обновляются display_name/username/updated_at; поле
        membership_state НЕ перетирается (меняется только явно через
        set_member_state). Значение пишется лишь при первой вставке.

        username ВСЕГДА нормализуется (единый нормализатор, ТЗ B1/B5): схеме и
        поиску не нужны «@»/регистр, привязка по username не зависит от того,
        какой путь записал запись (/start, roster, ensure_member).
        """
        username = normalize_username(m.username)
        with self.tx() as c:
            c.execute(
                """INSERT INTO members(tg_user_id, display_name, username, name_variants,
                       is_group_member, can_dm, registered_at, updated_at, membership_state)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(tg_user_id) DO UPDATE SET
                       display_name=excluded.display_name,
                       username=excluded.username,
                       updated_at=excluded.updated_at""",
                (
                    m.tg_user_id,
                    m.display_name,
                    username,
                    json.dumps(m.name_variants, ensure_ascii=False),
                    int(m.is_group_member),
                    int(m.can_dm),
                    iso(at),
                    iso(at),
                    m.membership_state.value,
                ),
            )

    def get_member(self, user_id: int) -> Member | None:
        row = self.conn.execute("SELECT * FROM members WHERE tg_user_id=?", (user_id,)).fetchone()
        return self._member_from_row(row) if row else None

    def list_members(self, state: MembershipState | None = None) -> list[Member]:
        """Все участники (state=None) или отфильтрованные по состоянию членства.

        Сортировка прежняя: display_name COLLATE NOCASE.
        """
        if state is None:
            rows = self.conn.execute(
                "SELECT * FROM members ORDER BY display_name COLLATE NOCASE"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM members WHERE membership_state=? ORDER BY display_name COLLATE NOCASE",
                (state.value,),
            ).fetchall()
        return [self._member_from_row(r) for r in rows]

    def list_active_members(self) -> list[Member]:
        """Только ACTIVE с реальным Telegram ID (синтетические id < 0 не включены)."""
        rows = self.conn.execute(
            """SELECT * FROM members WHERE membership_state=? AND tg_user_id > 0
               ORDER BY display_name COLLATE NOCASE""",
            (MembershipState.ACTIVE.value,),
        ).fetchall()
        return [self._member_from_row(r) for r in rows]

    def get_member_by_username(self, norm_username: str) -> Member | None:
        """Поиск по username (единый нормализатор, ТЗ B1/B5).

        Аргумент нормализуется здесь, поэтому любой вызывающий (roster,
        /start, привязка PENDING) находит запись независимо от «@», регистра и
        лишних пробелов: пользователь `Alice` находит добавленного `@ALICE`.

        Если с одним username несколько записей (конфликт разных реальных
        Telegram ID, ТЗ B2), возвращается ДЕТЕРМИНИРОВАННО одна: сначала
        реальный ID, из них наименьший; синтетические — лишь если реальных нет.
        """
        norm = normalize_username(norm_username)
        if not norm:
            return None
        row = self.conn.execute(
            "SELECT * FROM members WHERE username=? "
            "ORDER BY (tg_user_id > 0) DESC, tg_user_id ASC LIMIT 1",
            (norm,),
        ).fetchone()
        return self._member_from_row(row) if row else None

    def find_members_by_username(self, raw_username: str | None) -> list[Member]:
        """Все записи с этим username (нормализованным) — для диагностики конфликтов.

        Возвращает список (может быть >1: разные реальные ID с одним ником —
        смена владельца, ТЗ B2). Пустой username -> [].
        """
        norm = normalize_username(raw_username)
        if not norm:
            return []
        rows = self.conn.execute("SELECT * FROM members WHERE username=?", (norm,)).fetchall()
        return [self._member_from_row(r) for r in rows]

    # ==== прогоны анализа (ТЗ A5) ====
    def start_analysis_run(
        self,
        session_id: int,
        trigger_kind: str,
        *,
        trigger_update_id: int | None = None,
        corpus_hash: str = "",
        model: str | None = None,
        at: datetime | None = None,
    ) -> int:
        """Атомарно зафиксировать НАЧАЛО прогона ДО сетевого вызова (ТЗ A7/E2).

        Возвращает id прогона. Повторная доставка того же командо-события не
        создаёт второй прогон (дедуп по trigger_update_id, если задан).
        """
        with self.tx() as c:
            if trigger_update_id is not None:
                row = c.execute(
                    "SELECT id FROM analysis_runs WHERE trigger_update_id=? AND trigger_kind=?",
                    (trigger_update_id, trigger_kind),
                ).fetchone()
                if row is not None:
                    return int(row["id"])
            cur = c.execute(
                """INSERT INTO analysis_runs(session_id, trigger_kind, trigger_update_id,
                       corpus_hash, started_at, state, model)
                   VALUES(?,?,?,?,?, 'running', ?)""",
                (
                    session_id,
                    trigger_kind,
                    trigger_update_id,
                    corpus_hash,
                    iso(at) or utcnow_iso(),
                    model,
                ),
            )
            return int(cur.lastrowid)

    def finish_analysis_run(
        self,
        run_id: int,
        *,
        state: str,
        raw_response: str | None = None,
        validation_report: str | None = None,
        error_code: str | None = None,
        usage_json: str | None = None,
        model: str | None = None,
        at: datetime | None = None,
    ) -> None:
        """Завершить прогон: сохранить сырой ответ/отчёт/ошибку и состояние."""
        with self.tx() as c:
            c.execute(
                """UPDATE analysis_runs SET completed_at=?, state=?, raw_response=?,
                       validation_report=?, error_code=?, usage_json=?,
                       model=COALESCE(?, model)
                   WHERE id=?""",
                (
                    iso(at) or utcnow_iso(),
                    state,
                    raw_response,
                    validation_report,
                    error_code,
                    usage_json,
                    model,
                    run_id,
                ),
            )

    def save_analysis_raw(self, run_id: int, raw_response: str) -> None:
        """Сохранить СЫРОЙ ответ модели ДО валидации (ТЗ A5): при сбое разбора
        ответ доступен для локального повторного разбора без сети."""
        with self.tx() as c:
            c.execute("UPDATE analysis_runs SET raw_response=? WHERE id=?", (raw_response, run_id))

    def get_analysis_run(self, run_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def latest_analysis_run(
        self, session_id: int, state: str | None = None, trigger_kind: str | None = None
    ) -> dict | None:
        """Последний прогон сессии (опц. по состоянию/типу триггера)."""
        q = "SELECT * FROM analysis_runs WHERE session_id=?"
        args: list = [session_id]
        if state is not None:
            q += " AND state=?"
            args.append(state)
        if trigger_kind is not None:
            q += " AND trigger_kind=?"
            args.append(trigger_kind)
        q += " ORDER BY id DESC LIMIT 1"
        row = self.conn.execute(q, args).fetchone()
        return dict(row) if row else None

    def list_analysis_runs(self, session_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM analysis_runs WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def analysis_run_for_update(self, trigger_update_id: int, trigger_kind: str) -> dict | None:
        """Прогон, привязанный к конкретному событию команды (ТЗ A7/C5).

        Повторная доставка того же Telegram update не должна приводить ко
        второму сетевому вызову: если для этого события уже есть прогон, он
        возвращается, и новый запрос не выполняется.
        """
        row = self.conn.execute(
            "SELECT * FROM analysis_runs WHERE trigger_update_id=? AND trigger_kind=? "
            "ORDER BY id DESC LIMIT 1",
            (trigger_update_id, trigger_kind),
        ).fetchone()
        return dict(row) if row else None

    def has_processed_corpus(self, session_id: int, corpus_hash: str) -> dict | None:
        """Прогон этой сессии по ТОМУ ЖЕ каноническому корпусу (ТЗ C4.5/C4.6).

        Возвращает успешный (complete/partial) прогон с тем же corpus_hash либо
        None. Используется, чтобы не платить за повторный вызов ИИ на
        неизменённом корпусе.
        """
        if not corpus_hash:
            return None
        row = self.conn.execute(
            "SELECT * FROM analysis_runs WHERE session_id=? AND corpus_hash=? "
            "AND state IN ('complete','partial') ORDER BY id DESC LIMIT 1",
            (session_id, corpus_hash),
        ).fetchone()
        return dict(row) if row else None

    def last_failed_run_with_raw(self, session_id: int) -> dict | None:
        """Последний неудачный прогон с сохранённым сырым ответом (ТЗ C4.6).

        Такой ответ можно перепроверить ЛОКАЛЬНО актуальным валидатором — без
        нового сетевого вызова.
        """
        row = self.conn.execute(
            "SELECT * FROM analysis_runs WHERE session_id=? AND state='failed' "
            "AND raw_response IS NOT NULL AND raw_response != '' ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

    def recently_closed_failed_session(self, now: datetime, days: int = 7) -> Session | None:
        """Неудачно закрытая сессия для восстановления по умолчанию (ТЗ C3).

        «Текущая сессия пуста, но непосредственно предшествующая завершилась
        неудачным анализом и содержит сохранённый корпус» — такая сессия может
        быть восстановлена в течение `days` суток после завершения. Возвращается
        последняя подходящая (closed / closed_no_protocol, анализ не удался,
        есть сохранённый корпус), иначе None.
        """
        row = self.conn.execute(
            """SELECT s.* FROM sessions s
               WHERE s.is_test=0
                 AND s.state IN ('closed','closed_no_protocol')
                 AND COALESCE(s.analysis_done,0)=0
                 AND s.closed_at IS NOT NULL
                 AND s.closed_at >= ?
                 AND EXISTS (SELECT 1 FROM protocol_messages p WHERE p.session_id=s.id)
               ORDER BY s.closed_at DESC, s.id DESC LIMIT 1""",
            (iso(now - timedelta(days=days)),),
        ).fetchone()
        return self._session_from_row(row) if row else None

    def get_session_by_id(self, session_id: int) -> Session | None:
        return self.get_session(session_id)

    def latest_regular_session_with_questions(self) -> Session | None:
        """Последняя обычная сессия, у которой есть подтверждённые вопросы.

        Для ручного протокола (ТЗ D2/D5): если текущая сессия пуста, отчёт
        может строиться по недавно закрытой сессии (корректирующая публикация),
        но НИКОГДА по нескольким сессиям сразу.
        """
        row = self.conn.execute(
            """SELECT s.* FROM sessions s
               WHERE s.is_test=0
                 AND EXISTS (SELECT 1 FROM questions q WHERE q.session_id=s.id)
               ORDER BY s.id DESC LIMIT 1"""
        ).fetchone()
        return self._session_from_row(row) if row else None

    # ==== ручные публикации протокола (ТЗ D5) ====
    def get_protocol_report(self, session_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM protocol_reports WHERE session_id=?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def save_protocol_report(
        self,
        session_id: int,
        *,
        content_hash: str,
        document: str,
        chat_id: int | None,
        message_id: int | None,
        prev_message_id: int | None,
        at: datetime | None = None,
        version: int | None = None,
    ) -> int:
        """Записать/обновить ручную публикацию; version++ при смене содержимого.

        Возвращает новую версию документа. Повторный вызов с тем же
        content_hash версию не увеличивает (идемпотентность D5). Явный
        `version` переопределяет автоинкремент: правка собственного сообщения
        (edit-in-place) НЕ создаёт новую версию, а публикация нового сообщения
        указывает номер явно.
        """
        with self.tx() as c:
            row = c.execute(
                "SELECT version, content_hash FROM protocol_reports WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if version is None:
                if row is None:
                    version = 1
                elif row["content_hash"] == content_hash:
                    version = int(row["version"])
                else:
                    version = int(row["version"]) + 1
            c.execute(
                """INSERT INTO protocol_reports(session_id, version, content_hash, chat_id,
                       message_id, prev_message_id, document, updated_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(session_id) DO UPDATE SET
                       version=excluded.version,
                       content_hash=excluded.content_hash,
                       chat_id=excluded.chat_id,
                       message_id=excluded.message_id,
                       prev_message_id=COALESCE(excluded.prev_message_id, protocol_reports.message_id),
                       document=excluded.document,
                       updated_at=excluded.updated_at""",
                (
                    session_id,
                    version,
                    content_hash,
                    chat_id,
                    message_id,
                    prev_message_id,
                    document,
                    iso(at) or utcnow_iso(),
                ),
            )
            return version

    def set_member_state(self, user_id: int, state: MembershipState, at: datetime) -> None:
        """Явная смена состояния членства (единственный путь изменения)."""
        with self.tx() as c:
            c.execute(
                "UPDATE members SET membership_state=?, updated_at=? WHERE tg_user_id=?",
                (state.value, iso(at), user_id),
            )

    def create_pending_member(
        self,
        username: str,
        display_name: str,
        at: datetime,
        *,
        created_flag: list[bool] | None = None,
    ) -> Member:
        """PENDING-запись с СИНТЕТИЧЕСКИМ отрицательным tg_user_id (счётчик в meta).

        Повторный вызов с тем же username возвращает существующую запись (без
        дубля). Поиск нормализованного username выполняется ВНУТРИ транзакции
        (ТЗ B5): параллельные попытки добавить один username не создают две
        PENDING-записи — второй вызов видит уже вставленную строку и возвращает её.

        `created_flag` (необязательный): если передан список, в него добавляется
        True при СОЗДАНИИ новой записи и False при возврате существующей — это
        позволяет вызвающему (roster) отличить честное создание от переиспользования
        в гонке (ТЗ B5).
        """
        norm = normalize_username(username)
        if not norm:
            raise ValueError("пустой username для pending-участника")
        with self.tx() as c:
            row = c.execute("SELECT * FROM members WHERE username=?", (norm,)).fetchone()
            if row is not None:
                existing = self._member_from_row(row)
                if created_flag is not None:
                    created_flag.append(False)
                return existing
            seq_row = c.execute("SELECT value FROM meta WHERE key='pending_member_seq'").fetchone()
            seq = int(seq_row["value"]) if seq_row else 0
            synth_id = -(seq + 1)
            c.execute(
                "INSERT INTO meta(key,value) VALUES('pending_member_seq',?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(seq + 1),),
            )
            c.execute(
                """INSERT INTO members(tg_user_id, display_name, username, name_variants,
                       is_group_member, can_dm, registered_at, updated_at, membership_state)
                   VALUES(?,?,?,?,0,0,?,?,?)""",
                (
                    synth_id,
                    display_name,
                    norm,
                    "[]",
                    iso(at),
                    iso(at),
                    MembershipState.PENDING.value,
                ),
            )
        if created_flag is not None:
            created_flag.append(True)
        m = self.get_member_by_username(norm)
        assert m is not None  # только что вставили
        return m

    def bind_member(self, pending: Member | int, real_user_id: int, at: datetime) -> Member | None:
        """Привязать PENDING-запись (tg_user_id < 0) к реальному Telegram ID.

        pending — Member (из create_pending_member) или его синтетический
        tg_user_id. Обновляется строка со СТАРЫМ синтетическим id.
        Возвращает обновлённого Member. Если real_user_id уже занят другой
        записью — ничего не меняет и возвращает None (чужая запись не
        перезаписывается: правило UX v2 §8.2).
        """
        if isinstance(pending, Member):
            old_id = pending.tg_user_id
        else:
            row = self.conn.execute(
                "SELECT tg_user_id FROM members WHERE tg_user_id=?", (pending,)
            ).fetchone()
            old_id = int(row["tg_user_id"]) if row else None
        if old_id is None or old_id >= 0:
            raise ValueError(f"bind_member: запись не pending (tg_user_id={old_id})")
        busy = self.conn.execute(
            "SELECT tg_user_id FROM members WHERE tg_user_id=?", (real_user_id,)
        ).fetchone()
        if busy:
            return None
        with self.tx() as c:
            c.execute(
                "UPDATE members SET tg_user_id=?, updated_at=? WHERE tg_user_id=?",
                (real_user_id, iso(at), old_id),
            )
        m = self.get_member(real_user_id)
        return m

    def set_member_group_flag(self, user_id: int, in_group: bool) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE members SET is_group_member=? WHERE tg_user_id=?", (int(in_group), user_id)
            )

    def set_member_dm_ok(self, user_id: int, ok: bool) -> None:
        with self.tx() as c:
            c.execute("UPDATE members SET can_dm=? WHERE tg_user_id=?", (int(ok), user_id))

    def add_name_variant(self, user_id: int, variant: str) -> None:
        m = self.get_member(user_id)
        if not m:
            return
        variants = [v for v in dict.fromkeys([*m.name_variants, variant]) if v]
        with self.tx() as c:
            c.execute(
                "UPDATE members SET name_variants=?, updated_at=? WHERE tg_user_id=?",
                (json.dumps(variants, ensure_ascii=False), utcnow_iso(), user_id),
            )

    # ==== запросы распознавания имён (UI-17) ====
    def create_name_request(
        self,
        session_id: int,
        norm_name: str,
        raw_name: str,
        at: datetime,
        recipient_ids: list[int],
    ) -> tuple[int, bool]:
        """Создать запрос распознавания имени.

        UNIQUE(session_id, norm_name): повтор того же имени в той же сессии НЕ
        создаёт дубль — возвращается (id_существующего, False). В новой
        сессии имя спрашивается снова. recipients — до трёх ACTIVE-участников;
        каждый получает строку в name_request_recipients (state='waiting').
        Возвращает (request_id, created_flag).
        """
        norm = _norm_name(norm_name)
        with self.tx() as c:
            row = c.execute(
                "SELECT id FROM name_requests WHERE session_id=? AND norm_name=?",
                (session_id, norm),
            ).fetchone()
            if row:
                rid = int(row["id"])
                c.executemany(
                    """INSERT OR IGNORE INTO name_request_recipients
                           (request_id, user_id, state, updated_at)
                       VALUES(?,?,'waiting',?)""",
                    [(rid, uid, iso(at)) for uid in recipient_ids],
                )
                return rid, False
            cur = c.execute(
                """INSERT INTO name_requests(session_id, norm_name, raw_name, state, created_at)
                   VALUES(?,?,?,'open',?)""",
                (session_id, norm, raw_name, iso(at)),
            )
            rid = int(cur.lastrowid)
            c.executemany(
                """INSERT INTO name_request_recipients
                       (request_id, user_id, state, updated_at)
                   VALUES(?,?,'waiting',?)""",
                [(rid, uid, iso(at)) for uid in recipient_ids],
            )
            return rid, True

    def get_name_request(self, request_id: int) -> NameRequest | None:
        row = self.conn.execute("SELECT * FROM name_requests WHERE id=?", (request_id,)).fetchone()
        return self._nr_from_row(row) if row else None

    def find_name_request(self, session_id: int, norm_name: str) -> NameRequest | None:
        row = self.conn.execute(
            "SELECT * FROM name_requests WHERE session_id=? AND norm_name=?",
            (session_id, _norm_name(norm_name)),
        ).fetchone()
        return self._nr_from_row(row) if row else None

    def list_name_requests(self, session_id: int) -> list[NameRequest]:
        rows = self.conn.execute(
            "SELECT * FROM name_requests WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        return [self._nr_from_row(r) for r in rows]

    @staticmethod
    def _nr_from_row(r: sqlite3.Row) -> NameRequest:
        return NameRequest(
            id=r["id"],
            session_id=r["session_id"],
            norm_name=r["norm_name"],
            raw_name=r["raw_name"],
            state=RequestState(r["state"]),
            resolution_user_id=r["resolution_user_id"],
            created_at=parse_iso(r["created_at"]),
            resolved_at=parse_iso(r["resolved_at"]),
        )

    def set_request_recipients(
        self, request_id: int, recipient_ids: list[int], at: datetime
    ) -> None:
        """Заменить набор получателей (используется тестами/админ-откатом)."""
        with self.tx() as c:
            c.execute("DELETE FROM name_request_recipients WHERE request_id=?", (request_id,))
            c.executemany(
                """INSERT INTO name_request_recipients
                       (request_id, user_id, state, updated_at)
                   VALUES(?,?,'waiting',?)""",
                [(request_id, uid, iso(at)) for uid in recipient_ids],
            )

    def list_recipients(self, request_id: int) -> list[dict]:
        """Строки получателей {request_id, user_id, message_id, state, updated_at}."""
        rows = self.conn.execute(
            "SELECT * FROM name_request_recipients WHERE request_id=? ORDER BY user_id",
            (request_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_recipient(
        self,
        request_id: int,
        user_id: int,
        state: str | None = None,
        message_id: int | None | bool = False,
        at: datetime | None = None,
    ) -> None:
        """Обновить получателя: state и/или message_id.

        message_id=False — «не менять» (по умолчанию), None — записать NULL,
        число — записать конкретный id сообщения. state — строка
        RecipientState ('waiting'|'answered'|'closed') или None («не менять»).
        """
        sets, vals = [], []
        if state is not None:
            sets.append("state=?")
            vals.append(state)
        if message_id is not False:
            sets.append("message_id=?")
            vals.append(message_id)
        if not sets:
            return
        sets.append("updated_at=?")
        vals.append(iso(at) if at else utcnow_iso())
        vals.extend([request_id, user_id])
        with self.tx() as c:
            c.execute(
                f"""UPDATE name_request_recipients SET {", ".join(sets)}
                    WHERE request_id=? AND user_id=?""",
                vals,
            )

    def try_resolve_request(
        self,
        request_id: int,
        state: RequestState,
        resolution_user_id: int | None,
        at: datetime,
    ) -> bool:
        """Атомарно закрыть запрос из OPEN: первый окончательный ответ принимается
        единственным (UX v2 §29.4).

        BEGIN IMMEDIATE + UPDATE ... WHERE state='open': гонка двух одновременных
        ответов даёт ровно один переход. True — этот вызов выиграл; False —
        запрос уже закрыт, данные не меняются. Ответивший получатель получает
        state='answered', остальные waiting-получатели — 'closed' (кнопки
        отозваны на уровне данных ещё до Telegram-удаления).
        """
        with self.tx() as c:  # BEGIN IMMEDIATE
            cur = c.execute(
                """UPDATE name_requests
                   SET state=?, resolution_user_id=?, resolved_at=?
                   WHERE id=? AND state='open'""",
                (state.value, resolution_user_id, iso(at), request_id),
            )
            if cur.rowcount != 1:
                return False
            if resolution_user_id is not None:
                c.execute(
                    """UPDATE name_request_recipients SET state='answered', updated_at=?
                       WHERE request_id=? AND user_id=?""",
                    (iso(at), request_id, resolution_user_id),
                )
            c.execute(
                """UPDATE name_request_recipients SET state='closed', updated_at=?
                   WHERE request_id=? AND state='waiting'""",
                (iso(at), request_id),
            )
            return True

    def reopen_request(self, request_id: int, at: datetime) -> None:
        """Вернуть запрос в open (админ-откат; в обычном потоке не используется)."""
        with self.tx() as c:
            c.execute(
                "UPDATE name_requests SET state='open', resolved_at=NULL WHERE id=?",
                (request_id,),
            )

    def expire_open_requests(self, session_id: int, at: datetime) -> int:
        """Все open-запросы сессии -> expired; waiting-получатели -> closed.

        RESOLVED/USERNAME не трогает. Возвращает число закрытых запросов.
        """
        with self.tx() as c:
            cur = c.execute(
                """UPDATE name_requests SET state='expired', resolved_at=?
                   WHERE session_id=? AND state='open'""",
                (iso(at), session_id),
            )
            n = cur.rowcount
            c.execute(
                """UPDATE name_request_recipients SET state='closed', updated_at=?
                   WHERE state='waiting' AND request_id IN (
                       SELECT id FROM name_requests WHERE session_id=?
                   )""",
                (iso(at), session_id),
            )
            return n

    def list_open_requests_for(self, user_id: int) -> list[NameRequest]:
        """Очередь пользователя: запросы в state='open', где его строка waiting."""
        rows = self.conn.execute(
            """SELECT nr.* FROM name_requests nr
               JOIN name_request_recipients rc ON rc.request_id = nr.id
               WHERE nr.state='open' AND rc.user_id=? AND rc.state='waiting'
               ORDER BY nr.id""",
            (user_id,),
        ).fetchall()
        return [self._nr_from_row(r) for r in rows]

    def link_questions_to_request(self, question_ids: list[int], request_id: int) -> None:
        """Привязать вопросы к запросу распознавания (questions.name_request_id)."""
        if not question_ids:
            return
        with self.tx() as c:
            placeholders = ", ".join("?" for _ in question_ids)
            c.execute(
                f"UPDATE questions SET name_request_id=? WHERE id IN ({placeholders})",
                (request_id, *question_ids),
            )

    def list_questions_by_request(self, request_id: int) -> list[Question]:
        rows = self.conn.execute(
            "SELECT * FROM questions WHERE name_request_id=? ORDER BY local_no",
            (request_id,),
        ).fetchall()
        return [self._q_from_row(r) for r in rows]

    # ==== ожидающие username («никого из списка», UX v2 §29.3) ====
    def add_pending_username(
        self,
        session_id: int,
        norm_username: str,
        raw_name: str,
        at: datetime,
        request_id: int | None = None,
    ) -> int:
        """Сохранить username как ожидающий идентификацию (без создания ACTIVE).

        username хранится нормализованным (см. normalize_username).
        """
        norm = normalize_username(norm_username) or norm_username.strip().lower()
        with self.tx() as c:
            cur = c.execute(
                """INSERT INTO pending_usernames(session_id, request_id, norm_username,
                       raw_name, created_at)
                   VALUES(?,?,?,?,?)""",
                (session_id, request_id, norm, raw_name, iso(at)),
            )
            return int(cur.lastrowid)

    def list_pending_usernames(self, session_id: int | None = None) -> list[dict]:
        if session_id is None:
            rows = self.conn.execute("SELECT * FROM pending_usernames ORDER BY id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM pending_usernames WHERE session_id=? ORDER BY id",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def find_pending_username(self, norm_username: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM pending_usernames WHERE norm_username=? ORDER BY id DESC LIMIT 1",
            (norm_username,),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _member_from_row(r: sqlite3.Row) -> Member:
        keys = set(r.keys())
        raw_state = r["membership_state"] if "membership_state" in keys else None
        try:
            state = MembershipState(raw_state) if raw_state else MembershipState.ACTIVE
        except ValueError:
            state = MembershipState.ACTIVE
        return Member(
            tg_user_id=r["tg_user_id"],
            display_name=r["display_name"],
            username=r["username"],
            name_variants=json.loads(r["name_variants"] or "[]"),
            is_group_member=bool(r["is_group_member"]),
            can_dm=bool(r["can_dm"]),
            registered_at=parse_iso(r["registered_at"]),
            updated_at=parse_iso(r["updated_at"]),
            membership_state=state,
        )

    # ==== сессии ====
    def create_session(
        self,
        cycle_start: datetime,
        cycle_end: datetime,
        state: SessionState,
        at: datetime,
        is_test: bool = False,
    ) -> Session:
        with self.tx() as c:
            cur = c.execute(
                """INSERT INTO sessions(cycle_start, cycle_end, state, is_test, created_at)
                   VALUES(?,?,?,?,?)""",
                (iso(cycle_start), iso(cycle_end), state.value, 1 if is_test else 0, iso(at)),
            )
            return self.get_session(cur.lastrowid)  # type: ignore[return-value]

    def get_session(self, session_id: int) -> Session | None:
        row = self.conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        return self._session_from_row(row) if row else None

    def find_session_by_cycle(self, cycle_start: datetime) -> Session | None:
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE cycle_start=? ORDER BY id DESC LIMIT 1",
            (iso(cycle_start),),
        ).fetchone()
        return self._session_from_row(row) if row else None

    def active_session(self) -> Session | None:
        """Активная сессия для КОНТРОЛЛЕРА (включая тестовую: кнопки работают одинаково)."""
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE state IN ('awaiting_protocol','collecting') ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return self._session_from_row(row) if row else None

    def active_regular_session(self) -> Session | None:
        """Активная сессия недельного цикла: тестовые (is_test=1) невидимы."""
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE state IN ('awaiting_protocol','collecting') AND is_test=0 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return self._session_from_row(row) if row else None

    def test_session(self) -> Session | None:
        """Активная тестовая сессия (is_test=1), отдельно от обычного цикла."""
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE state IN ('awaiting_protocol','collecting') AND is_test=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return self._session_from_row(row) if row else None

    def update_session(self, session_id: int, **fields) -> None:
        cols, vals = self._session_columns(fields)
        vals.append(session_id)
        with self.tx() as c:
            c.execute(f"UPDATE sessions SET {', '.join(cols)} WHERE id=?", (*vals,))

    @staticmethod
    def _session_from_row(r: sqlite3.Row) -> Session:
        return Session(
            id=r["id"],
            cycle_start=parse_iso(r["cycle_start"]),  # type: ignore[arg-type]
            cycle_end=parse_iso(r["cycle_end"]),  # type: ignore[arg-type]
            state=SessionState(r["state"]),
            reminder_sent=bool(r["reminder_sent"]),
            analysis_done=bool(r["analysis_done"]),
            snapshot_taken=bool(r["snapshot_taken"]),
            is_test=bool(r["is_test"]),
            published_at=parse_iso(r["published_at"]),
            closed_at=parse_iso(r["closed_at"]),
            protocol_message_id=r["protocol_message_id"],
            protocol_chat_id=r["protocol_chat_id"],
            llm_mode=r["llm_mode"],
            created_at=parse_iso(r["created_at"]),
        )

    # ==== сообщения протокола ====
    def upsert_protocol_message(
        self, session_id: int, msg: SourceMessage, score: float, at: datetime
    ) -> int:
        """Вставка/обновление сообщения по (chat_id, message_id).

        Повторная доставка того же message_id и поздние edit обновляют существующую строку.
        Возвращает id строки.
        """
        with self.tx() as c:
            row = c.execute(
                "SELECT id, edit_date FROM protocol_messages WHERE chat_id=? AND message_id=?",
                (msg.chat_id, msg.message_id),
            ).fetchone()
            payload = json.dumps(
                {
                    "thread_id": msg.thread_id,
                    "user_id": msg.user_id,
                    "user_name": msg.user_name,
                    "is_bot": msg.is_bot,
                    "kind": msg.kind,
                    "text": msg.text,
                    "blocks": [
                        {"text": b.text, "kind": b.kind, "entities_json": b.entities_json}
                        for b in msg.blocks
                    ],
                    "doc_name": msg.doc_name,
                    "doc_text": msg.doc_text,
                    "raw": msg.raw_json,
                    "date": iso(msg.date),
                },
                ensure_ascii=False,
            )
            if row:
                # обновляем текст/оценку при повторной доставке или позднем edit
                new_edit = iso(msg.edit_date)
                c.execute(
                    """UPDATE protocol_messages SET payload=?, candidate_score=?, edit_date=?,
                           updated_at=? WHERE id=?""",
                    (payload, score, new_edit, iso(at), row["id"]),
                )
                return int(row["id"])
            cur = c.execute(
                """INSERT INTO protocol_messages(session_id, chat_id, message_id, thread_id, kind,
                       payload, is_bot, candidate_score, edit_date, first_seen, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    session_id,
                    msg.chat_id,
                    msg.message_id,
                    msg.thread_id,
                    msg.kind,
                    payload,
                    int(msg.is_bot),
                    score,
                    iso(msg.edit_date),
                    iso(at),
                    iso(at),
                ),
            )
            return int(cur.lastrowid)

    def list_protocol_messages(self, session_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM protocol_messages WHERE session_id=? ORDER BY candidate_score DESC, message_id DESC",
            (session_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out

    def list_chronological_messages(self, session_id: int) -> list[dict]:
        """Все сохранённые сообщения сессии в ХРОНОЛОГИЧЕСКОМ порядке.

        Порядок: дата отправки из payload (ISO, растёт монотонно), затем
        message_id (разрыв совпадений и правок). Используется построением
        недельного корпуса: исходный порядок сообщений неприкосновенен.
        """
        rows = self.conn.execute(
            "SELECT * FROM protocol_messages WHERE session_id=? ORDER BY message_id",
            (session_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out

    # ==== вопросы ====
    def insert_question(
        self,
        session_id: int,
        local_no: int,
        source_anchor: str,
        source_text: str,
        category: Category,
        assignee_id: int | None,
        assignee_name: str | None,
        owner_guess: str | None = None,
        owner_confidence: float | None = None,
        llm_notes: str | None = None,
        at: datetime | None = None,
        status: Status = Status.NO_ANSWER,
        reported_state: str | None = None,
        decision_state: str | None = None,
        due_date: str | None = None,
    ) -> int:
        with self.tx() as c:
            try:
                cur = c.execute(
                    """INSERT INTO questions(session_id, local_no, source_anchor, source_text, category,
                           assignee_id, assignee_name, owner_guess, owner_confidence, llm_notes,
                           reported_state, decision_state, due_date, status, created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        session_id,
                        local_no,
                        source_anchor,
                        source_text,
                        category.value,
                        assignee_id,
                        assignee_name,
                        owner_guess,
                        owner_confidence,
                        llm_notes,
                        reported_state,
                        decision_state,
                        due_date,
                        status.value,
                        iso(at or datetime.now(tz=UTC)),
                    ),
                )
                return int(cur.lastrowid)
            except sqlite3.IntegrityError:
                # (session_id, local_no) уже есть: идемпотентный повтор анализа
                row = c.execute(
                    "SELECT id FROM questions WHERE session_id=? AND local_no=?",
                    (session_id, local_no),
                ).fetchone()
                return int(row["id"])

    @staticmethod
    def _insert_question_rows(c, session_id: int, rows: list[dict], at: datetime | None) -> int:
        """Вставка набора вопросов в переданной транзакции (общая для методов)."""
        created = 0
        created_at = iso(at) if at is not None else utcnow_iso()
        for r in rows:
            params = _question_row_params(session_id, int(r["local_no"]), r, created_at)
            try:
                c.execute(_INSERT_QUESTION_SQL, params)
                created += 1
            except sqlite3.IntegrityError:
                # идемпотентный повтор анализа: строка уже вставлена ранее
                row = c.execute(
                    "SELECT id FROM questions WHERE session_id=? AND local_no=?",
                    (session_id, int(r["local_no"])),
                ).fetchone()
                if row is None:
                    raise  # НЕ дубль (NOT NULL/иное) — откат всей транзакции
        return created

    def commit_analysis(
        self,
        session_id: int,
        rows: list[dict],
        session_fields: dict,
        at: datetime | None = None,
    ) -> int:
        """АТОМАРНО зафиксировать ПЕРВЫЙ анализ: заменить вопросы сессии и
        перевести её в COLLECTING в ОДНОЙ транзакции.

        Вызывается только для сессии, ещё не помеченной analysis_done (то есть
        опросов по прежним вопросам не рассылалось и нарушения состояния
        пользователей нет): старый, незавершённый набор вопросов удаляется
        целиком и заменяется новым — смешения двух разборов и устаревших
        local_no не бывает. Сбой между вставкой вопросов и сменой состояния
        невозможен: оба шага — одна транзакция. Возвращает число вставленных
        вопросов.
        """
        with self.tx() as c:
            c.execute("DELETE FROM questions WHERE session_id=?", (session_id,))
            created = self._insert_question_rows(c, session_id, rows, at)
            cols, vals = self._session_columns(session_fields)
            c.execute(f"UPDATE sessions SET {', '.join(cols)} WHERE id=?", (*vals, session_id))
        return created

    def merge_analysis(
        self,
        session_id: int,
        rows: list[dict],
        session_fields: dict,
        at: datetime | None = None,
    ) -> dict:
        """ПОВТОРНЫЙ анализ той же сессии: сохранить уже найденное, добавить новое.

        Идентичность вопроса определяется ИСТОЧНИКОМ (ТЗ C6): id сообщения
        корпуса + проверенный диапазон цитаты в исходном тексте (см. `_quote_key`).
        Одинаковый текст в РАЗНЫХ сообщениях — разные вопросы и НЕ схлопывается.
        Формулировка title в идентичности НЕ участвует. Поэтому:
        - совпавший вопрос НЕ переписывается: ответственный, статус, ответ,
          комментарий, история передач, version и not_task сохраняются;
        - новые самостоятельные вопросы добавляются с новым local_no;
        - прежние ответы и статусы никогда не стираются и не обнуляются.

        НЕОДНОЗНАЧНОЕ сопоставление при повторном анализе НЕ разрешается молча:
        новый пункт, который ссылается на ТОТ ЖЕ источник, что и уже сохранённый
        вопрос, но имеет иную содержательную подпись (категория/ответственный), не
        может быть однозначно отождествлён ни со старым вопросом, ни с заведомо
        новым. Такой пункт НЕ вставляется (прежние ответы/назначения сохранены,
        повторных опросов нет) и возвращается в списке `ambiguous` — на
        административную проверку.

        Возвращает {"created": N, "kept": M, "new_keys": [...], "ambiguous": [...]}.
        """
        with self.tx() as c:
            existing = c.execute(
                "SELECT id, local_no, source_anchor, source_text, source_message_id, "
                "quote_start, quote_end, category, assignee_name FROM questions "
                "WHERE session_id=?",
                (session_id,),
            ).fetchall()
            seen: dict[str, int] = {}
            range_sigs: dict[str, set[str]] = {}
            max_no = 0
            for r in existing:
                key = _quote_key(
                    r["source_text"],
                    r["source_anchor"],
                    r["source_message_id"],
                    r["quote_start"],
                    r["quote_end"],
                    r["category"],
                    r["assignee_name"],
                )
                seen[key] = int(r["id"])
                rng = _range_key(r["source_message_id"], r["quote_start"], r["quote_end"])
                if rng is not None:
                    range_sigs.setdefault(rng, set()).add(
                        _item_sig(r["category"], r["assignee_name"])
                    )
                max_no = max(max_no, int(r["local_no"]))
            created = 0
            kept = 0
            new_keys: list[str] = []
            ambiguous: list[dict] = []
            inserted_sigs: dict[str, set[str]] = {}
            for row in rows:
                key = _quote_key(
                    row.get("source_text"),
                    row.get("source_anchor"),
                    row.get("source_message_id"),
                    row.get("quote_start"),
                    row.get("quote_end"),
                    row.get("category"),
                    row.get("assignee_name"),
                )
                if key in seen:
                    kept += 1
                    continue
                rng = _range_key(
                    row.get("source_message_id"), row.get("quote_start"), row.get("quote_end")
                )
                sig = _item_sig(row.get("category"), row.get("assignee_name"))
                if rng is not None:
                    known = range_sigs.get(rng) or set()
                    done = inserted_sigs.get(rng) or set()
                    if rng in range_sigs and sig not in known:
                        # тот же источник, но иная суть — однозначно сопоставить
                        # нельзя: на административную проверку, не вставляем.
                        ambiguous.append(row)
                        continue
                    if sig in done:
                        # повтор одного и того же нового пункта внутри прогона
                        continue
                max_no += 1
                params = _question_row_params(
                    session_id, max_no, row, iso(at) if at is not None else utcnow_iso()
                )
                cur = c.execute(_INSERT_QUESTION_SQL, params)
                created += 1
                seen[key] = int(cur.lastrowid)
                new_keys.append(key)
                if rng is not None:
                    inserted_sigs.setdefault(rng, set()).add(sig)
            if session_fields:
                cols, vals = self._session_columns(session_fields)
                c.execute(f"UPDATE sessions SET {', '.join(cols)} WHERE id=?", (*vals, session_id))
        return {
            "created": created,
            "kept": kept,
            "new_keys": new_keys,
            "ambiguous": ambiguous,
        }

    # ==== реестр неподтверждённых пунктов (ТЗ A6) ====
    def replace_unverified_items(
        self, session_id: int, run_id: int | None, items: list[dict]
    ) -> int:
        """Заменить реестр неподтверждённых пунктов сессии (атомарно).

        Неподтверждённые пункты НЕ становятся вопросами: они не назначаются,
        не опрашиваются и не публикуются как факты, но не исчезают без следа.
        """
        with self.tx() as c:
            c.execute("DELETE FROM unverified_items WHERE session_id=?", (session_id,))
            for it in items:
                c.execute(
                    """INSERT INTO unverified_items(session_id, run_id, source_message_id,
                           quote, reason, category, title, created_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        session_id,
                        run_id,
                        str(it.get("source_message_id") or "") or None,
                        it.get("quote") or "",
                        it.get("reason") or "",
                        str(it.get("category") or ""),
                        it.get("title"),
                        utcnow_iso(),
                    ),
                )
            return len(items)

    def list_unverified_items(self, session_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM unverified_items WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def count_unverified_items(self, session_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM unverified_items WHERE session_id=?", (session_id,)
        ).fetchone()
        return int(row["n"]) if row else 0

    @staticmethod
    def _session_columns(fields: dict) -> tuple[list[str], list]:
        allowed = {
            "state",
            "reminder_sent",
            "analysis_done",
            "snapshot_taken",
            "published_at",
            "closed_at",
            "protocol_message_id",
            "protocol_chat_id",
            "llm_mode",
        }
        cols, vals = [], []
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"недопустимое поле sessions.{k}")
            if isinstance(v, SessionState):
                v = v.value
            if isinstance(v, datetime):
                v = iso(v)
            cols.append(f"{k}=?")
            vals.append(v)
        return cols, vals

    def get_question(self, qid: int) -> Question | None:
        row = self.conn.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
        return self._q_from_row(row) if row else None

    def list_questions(self, session_id: int) -> list[Question]:
        rows = self.conn.execute(
            "SELECT * FROM questions WHERE session_id=? ORDER BY local_no", (session_id,)
        ).fetchall()
        return [self._q_from_row(r) for r in rows]

    @staticmethod
    def _q_from_row(r: sqlite3.Row) -> Question:
        hist = []
        for e in json.loads(r["forward_history"] or "[]"):
            hist.append(
                ForwardEvent(
                    from_user=e.get("from_user"),
                    to_user=e.get("to_user"),
                    to_name=e.get("to_name"),
                    at=parse_iso(e.get("at")) or datetime.now(tz=UTC),
                )
            )
        return Question(
            id=r["id"],
            session_id=r["session_id"],
            local_no=r["local_no"],
            source_anchor=r["source_anchor"],
            source_text=r["source_text"],
            category=Category(r["category"]),
            status=Status(r["status"]),
            assignee_id=r["assignee_id"],
            assignee_name=r["assignee_name"],
            owner_guess=r["owner_guess"],
            owner_confidence=r["owner_confidence"],
            llm_notes=r["llm_notes"],
            reported_state=r["reported_state"],
            decision_state=r["decision_state"],
            due_date=r["due_date"],
            not_task=bool(r["not_task"]),
            comment=r["comment"],
            answered_at=parse_iso(r["answered_at"]),
            version=r["version"],
            forward_history=hist,
            name_request_id=r["name_request_id"],
            created_at=parse_iso(r["created_at"]),
            source_message_id=r["source_message_id"],
            quote_start=r["quote_start"],
            quote_end=r["quote_end"],
        )

    def update_question(self, qid: int, **fields) -> int:
        """Обновление с автоматическим приращением version (для защиты кнопок).

        Поля forward_history/comment/status/assignee... Должно вызываться в транзакции.
        Возвращает новую версию.
        """
        allowed = {
            "status",
            "category",
            "assignee_id",
            "assignee_name",
            "owner_guess",
            "owner_confidence",
            "llm_notes",
            "reported_state",
            "decision_state",
            "due_date",
            "not_task",
            "comment",
            "answered_at",
            "forward_history",
            "source_text",
            "name_request_id",
        }
        sets = []
        vals = []
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"недопустимое поле questions.{k}")
            if isinstance(v, Status | Category):
                v = v.value
            if isinstance(v, datetime):
                v = iso(v)
            if k == "forward_history":
                v = json.dumps(
                    [
                        {
                            "from_user": e.from_user,
                            "to_user": e.to_user,
                            "to_name": e.to_name,
                            "at": iso(e.at),
                        }
                        for e in v
                    ],
                    ensure_ascii=False,
                )
            sets.append(f"{k}=?")
            vals.append(v)
        if not sets:  # пустое обновление: версия не растёт, SQL не ломается
            row = self.conn.execute("SELECT version FROM questions WHERE id=?", (qid,)).fetchone()
            if row is None:
                raise KeyError(qid)
            return int(row["version"])
        with self.tx() as c:
            row = c.execute("SELECT version FROM questions WHERE id=?", (qid,)).fetchone()
            if row is None:
                raise KeyError(qid)
            new_ver = row["version"] + 1
            c.execute(
                f"UPDATE questions SET {', '.join(sets)}, version=? WHERE id=?",
                (*vals, new_ver, qid),
            )
            return new_ver

    # ==== ui_state ====
    def get_ui_state(self, user_id: int) -> dict:
        row = self.conn.execute("SELECT * FROM ui_state WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            return {
                "user_id": user_id,
                "chat_id": None,
                "message_id": None,
                "screen": {"s": "main"},
            }
        return {
            "user_id": user_id,
            "chat_id": row["chat_id"],
            "message_id": row["message_id"],
            "screen": json.loads(row["screen"]),
        }

    def set_ui_state(
        self, user_id: int, chat_id: int | None, message_id: int | None, screen: dict
    ) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO ui_state(user_id, chat_id, message_id, screen, updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id,
                       message_id=excluded.message_id, screen=excluded.screen, updated_at=excluded.updated_at""",
                (
                    user_id,
                    chat_id,
                    message_id,
                    json.dumps(screen, ensure_ascii=False),
                    utcnow_iso(),
                ),
            )

    # ==== 0.2.2: единый владелец UI ====
    def get_ui_owner(self, user_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM ui_ownership WHERE user_id=?", (int(user_id),)
        ).fetchone()
        return dict(row) if row else None

    def claim_ui_owner(
        self, user_id: int, chat_id: int, message_id: int, kind: str = "legacy:main"
    ) -> int:
        """Атомарно назначить единственное актуальное интерактивное сообщение.

        Совместимое зеркало ui_state.message_id меняется в той же транзакции.
        """
        now = utcnow_iso()
        with self.tx() as c:
            old = c.execute(
                "SELECT message_id, kind, generation FROM ui_ownership WHERE user_id=?",
                (int(user_id),),
            ).fetchone()
            if old is not None and old["message_id"] == int(message_id):
                generation = int(old["generation"])
                c.execute(
                    "UPDATE ui_ownership SET chat_id=?, kind=?, updated_at=? WHERE user_id=?",
                    (int(chat_id), kind, now, int(user_id)),
                )
            else:
                generation = (int(old["generation"]) if old is not None else 0) + 1
                c.execute(
                    "INSERT INTO ui_ownership(user_id, chat_id, message_id, kind, generation, updated_at)"
                    " VALUES(?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET"
                    " chat_id=excluded.chat_id, message_id=excluded.message_id,"
                    " kind=excluded.kind, generation=excluded.generation, updated_at=excluded.updated_at",
                    (int(user_id), int(chat_id), int(message_id), kind, generation, now),
                )
            exists = c.execute(
                "SELECT 1 FROM ui_state WHERE user_id=?", (int(user_id),)
            ).fetchone()
            if exists:
                c.execute(
                    "UPDATE ui_state SET chat_id=?, message_id=?, updated_at=? WHERE user_id=?",
                    (int(chat_id), int(message_id), now, int(user_id)),
                )
        return generation

    def retire_ui_owner(self, user_id: int) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE ui_ownership SET message_id=NULL, updated_at=? WHERE user_id=?",
                (utcnow_iso(), int(user_id)),
            )

    # ==== 0.2.2: отклонение PENDING и восстановление ====
    def reject_pending_member(self, target_user_id: int, admin_id: int, at: datetime) -> str:
        """PENDING -> ARCHIVED с записью решения. Идемпотентно, только PENDING."""
        if target_user_id <= 0 or target_user_id == admin_id:
            return "invalid"
        with self.tx() as c:
            row = c.execute(
                "SELECT membership_state FROM members WHERE tg_user_id=?",
                (int(target_user_id),),
            ).fetchone()
            if row is None:
                return "missing"
            state = row["membership_state"]
            if state == MembershipState.PENDING.value:
                c.execute(
                    "UPDATE members SET membership_state=?, updated_at=? WHERE tg_user_id=?"
                    " AND membership_state=?",
                    (
                        MembershipState.ARCHIVED.value,
                        iso(at),
                        int(target_user_id),
                        MembershipState.PENDING.value,
                    ),
                )
                c.execute(
                    "INSERT INTO member_decisions(target_user_id, decision, decided_by, decided_at)"
                    " VALUES(?,?,?,?) ON CONFLICT(target_user_id) DO UPDATE SET"
                    " decision=excluded.decision, decided_by=excluded.decided_by, decided_at=excluded.decided_at",
                    (int(target_user_id), "rejected_pending", int(admin_id), iso(at)),
                )
                return "rejected"
            decision = c.execute(
                "SELECT decision FROM member_decisions WHERE target_user_id=?",
                (int(target_user_id),),
            ).fetchone()
            if state == MembershipState.ARCHIVED.value and decision and decision["decision"] == "rejected_pending":
                return "already_rejected"
            if state == MembershipState.ACTIVE.value:
                return "active"
            if decision and decision["decision"] == "rejected_pending":
                return "already_rejected"
            return "not_pending"

    def restore_rejected_member(self, target_user_id: int, admin_id: int, at: datetime) -> bool:
        """Восстановление отклонённой PENDING-заявки ровно в PENDING (не ACTIVE)."""
        with self.tx() as c:
            row = c.execute(
                "SELECT membership_state FROM members WHERE tg_user_id=?",
                (int(target_user_id),),
            ).fetchone()
            decision = c.execute(
                "SELECT decision FROM member_decisions WHERE target_user_id=?",
                (int(target_user_id),),
            ).fetchone()
            if (
                row is None
                or row["membership_state"] != MembershipState.ARCHIVED.value
                or decision is None
                or decision["decision"] != "rejected_pending"
            ):
                return False
            c.execute(
                "UPDATE members SET membership_state=?, updated_at=? WHERE tg_user_id=?"
                " AND membership_state=?",
                (
                    MembershipState.PENDING.value,
                    iso(at),
                    int(target_user_id),
                    MembershipState.ARCHIVED.value,
                ),
            )
            c.execute(
                "UPDATE member_decisions SET decision='restored_pending', decided_by=?, decided_at=?"
                " WHERE target_user_id=?",
                (int(admin_id), iso(at), int(target_user_id)),
            )
            return True

    def get_member_decision(self, target_user_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT decision FROM member_decisions WHERE target_user_id=?",
            (int(target_user_id),),
        ).fetchone()
        return str(row["decision"]) if row else None

    def bump_screen_version(self, user_id: int) -> int:
        """Версия экрана: прочитать screen JSON, увеличить поле 'v' (или 1) и
        вернуть новую. Сохранение (set_ui_state) делает вызывающий."""
        screen = self.get_ui_state(user_id).get("screen") or {}
        try:
            v = int(screen.get("v", 0))
        except (TypeError, ValueError):
            v = 0
        return v + 1

    # ==== доставка опросов ====
    def upsert_poll_delivery(
        self,
        session_id: int,
        user_id: int,
        status: str,
        message_id: int | None = None,
        error: str | None = None,
        attempts: int | None = None,
    ) -> None:
        with self.tx() as c:
            if attempts is None:
                row = c.execute(
                    "SELECT attempts FROM poll_delivery WHERE session_id=? AND user_id=?",
                    (session_id, user_id),
                ).fetchone()
                attempts = (row["attempts"] if row else 0) + 1
            c.execute(
                """INSERT INTO poll_delivery(session_id, user_id, status, attempts, last_error, message_id, updated_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(session_id, user_id) DO UPDATE SET status=excluded.status,
                       attempts=excluded.attempts, last_error=excluded.last_error,
                       message_id=COALESCE(excluded.message_id, poll_delivery.message_id),
                       updated_at=excluded.updated_at""",
                (session_id, user_id, status, attempts, error, message_id, utcnow_iso()),
            )

    def poll_delivery(self, session_id: int, user_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM poll_delivery WHERE session_id=? AND user_id=?", (session_id, user_id)
        ).fetchone()
        return dict(row) if row else None

    def list_poll_delivery(self, session_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM poll_delivery WHERE session_id=?", (session_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ==== снимок и outbox ====
    def save_snapshot(self, session_id: int, data: dict, at: datetime) -> bool:
        """Идемпотентно: повторный вызов для той же сессии НЕ перезаписывает снимок."""
        with self.tx() as c:
            try:
                c.execute(
                    "INSERT INTO snapshots(session_id, created_at, data) VALUES(?,?,?)",
                    (session_id, iso(at), json.dumps(data, ensure_ascii=False)),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def get_snapshot(self, session_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM snapshots WHERE session_id=?", (session_id,)
        ).fetchone()
        return json.loads(row["data"]) if row else None

    def enqueue_outbox(self, session_id: int, kind: str, payload: dict) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO outbox(session_id, kind, payload, created_at) VALUES(?,?,?,?)",
                (session_id, kind, json.dumps(payload, ensure_ascii=False), utcnow_iso()),
            )
            return int(cur.lastrowid)

    def pending_outbox(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE status='pending' ORDER BY id"
        ).fetchall()
        return [{**r, "payload": json.loads(r["payload"])} for r in rows]

    def outbox_by_session(self, session_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        return [{**r, "payload": json.loads(r["payload"])} for r in rows]

    def mark_outbox(
        self,
        outbox_id: int,
        status: str,
        tg_message_id: int | None = None,
        error: str | None = None,
    ) -> None:
        with self.tx() as c:
            c.execute(
                """UPDATE outbox SET status=?, attempts=attempts+1, last_error=?,
                       tg_message_id=COALESCE(?, tg_message_id),
                       sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END
                   WHERE id=?""",
                (status, error, tg_message_id, status, utcnow_iso(), outbox_id),
            )

    # ==== журнал ====
    def log(self, kind: str, detail: str = "") -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO event_log(at, kind, detail) VALUES(?,?,?)",
                (utcnow_iso(), kind, detail),
            )

    def last_log(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM event_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def snapshot_questions(
    questions: list[Question], session: Session, now: datetime | None = None
) -> dict:
    """Неизменяемый снимок вопросов сессии для публикации.

    now — момент фиксации снимка (инжектируемые часы): попадает в taken_at, по
    нему рендерер проставляет дату АКТУАЛИЗАЦИИ. Без now берётся utcnow (боевой
    путь); тесты обязаны передавать замороженное время — иначе отчёт содержал
    бы дату прогона.
    """
    return {
        "session_id": session.id,
        "cycle_start": iso(session.cycle_start),
        "cycle_end": iso(session.cycle_end),
        "is_test": bool(session.is_test),
        "taken_at": iso(now) if now is not None else utcnow_iso(),
        "questions": [
            {
                "id": q.id,
                "local_no": q.local_no,
                "source_anchor": q.source_anchor,
                "source_text": q.source_text,
                "category": q.category.value,
                "status": q.status.value,
                "assignee_id": q.assignee_id,
                "assignee_name": q.assignee_name,
                "owner_guess": q.owner_guess,
                "reported_state": q.reported_state,
                "decision_state": q.decision_state,
                "due_date": q.due_date,
                "not_task": q.not_task,
                "comment": q.comment,
                "forward_history": [
                    {
                        "from_user": e.from_user,
                        "to_user": e.to_user,
                        "to_name": e.to_name,
                        "at": iso(e.at),
                    }
                    for e in q.forward_history
                ],
            }
            for q in questions
        ],
    }
