"""SQLite-хранилище. Все изменения — транзакционные. Все метки времени — ISO UTC.

Принципы:
- один файл БД (WAL), одна запись соединения на процесс;
- идемпотентность: processed_updates и upsert-семантика ключевых таблиц;
- перезапуск безопасен: активная сессия и исходы восстанавливаются из БД.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from .domain import (
    Category,
    ForwardEvent,
    Member,
    Question,
    Session,
    SessionState,
    SourceMessage,
    Status,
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
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS processed_updates (
    update_id INTEGER PRIMARY KEY,
    processed_at TEXT NOT NULL
);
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
    not_task INTEGER NOT NULL DEFAULT 0,
    comment TEXT,
    answered_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    forward_history TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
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


# Идемпотентные миграции для баз, созданных прежними версиями схемы.
# Формат: (таблица, колонка, DDL-определение). Добавление колонки через
# ALTER TABLE ... ADD COLUMN безопасно повторять под проверкой наличия.
_MIGRATIONS: list[tuple[str, str, str]] = [
    ("sessions", "is_test", "INTEGER NOT NULL DEFAULT 0"),
]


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
    conn.commit()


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

    # ==== участники ====
    def upsert_member(self, m: Member, at: datetime) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO members(tg_user_id, display_name, username, name_variants,
                       is_group_member, can_dm, registered_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(tg_user_id) DO UPDATE SET
                       display_name=excluded.display_name,
                       username=excluded.username,
                       updated_at=excluded.updated_at""",
                (
                    m.tg_user_id,
                    m.display_name,
                    m.username,
                    json.dumps(m.name_variants, ensure_ascii=False),
                    int(m.is_group_member),
                    int(m.can_dm),
                    iso(at),
                    iso(at),
                ),
            )

    def get_member(self, user_id: int) -> Member | None:
        row = self.conn.execute("SELECT * FROM members WHERE tg_user_id=?", (user_id,)).fetchone()
        return self._member_from_row(row) if row else None

    def list_members(self) -> list[Member]:
        rows = self.conn.execute(
            "SELECT * FROM members ORDER BY display_name COLLATE NOCASE"
        ).fetchall()
        return [self._member_from_row(r) for r in rows]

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

    @staticmethod
    def _member_from_row(r: sqlite3.Row) -> Member:
        return Member(
            tg_user_id=r["tg_user_id"],
            display_name=r["display_name"],
            username=r["username"],
            name_variants=json.loads(r["name_variants"] or "[]"),
            is_group_member=bool(r["is_group_member"]),
            can_dm=bool(r["can_dm"]),
            registered_at=parse_iso(r["registered_at"]),
            updated_at=parse_iso(r["updated_at"]),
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
    ) -> int:
        with self.tx() as c:
            try:
                cur = c.execute(
                    """INSERT INTO questions(session_id, local_no, source_anchor, source_text, category,
                           assignee_id, assignee_name, owner_guess, owner_confidence, llm_notes, status, created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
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
            not_task=bool(r["not_task"]),
            comment=r["comment"],
            answered_at=parse_iso(r["answered_at"]),
            version=r["version"],
            forward_history=hist,
            created_at=parse_iso(r["created_at"]),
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
            "not_task",
            "comment",
            "answered_at",
            "forward_history",
            "source_text",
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


def snapshot_questions(questions: list[Question], session: Session) -> dict:
    """Неизменяемый снимок вопросов сессии для публикации."""
    return {
        "session_id": session.id,
        "cycle_start": iso(session.cycle_start),
        "cycle_end": iso(session.cycle_end),
        "taken_at": utcnow_iso(),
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
