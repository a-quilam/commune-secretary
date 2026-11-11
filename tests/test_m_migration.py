"""Группа M: миграция схемы SQLite без пересоздания базы.

Реальный инцидент: база первой живой версии без колонки sessions.is_test;
новый код падал `sqlite3.OperationalError: no such column: is_test`.
Тесты создают базу СТАРОЙ схемы, наполняют данными, открывают через
connect() новой версии и проверяют: колонки добавлены, данные целы.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from commune_secretary.storage import Repo, backup_db, connect

OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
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
CREATE TABLE IF NOT EXISTS processed_updates (update_id INTEGER PRIMARY KEY, processed_at TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_start TEXT NOT NULL,
    cycle_end TEXT NOT NULL,
    state TEXT NOT NULL,
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    analysis_done INTEGER NOT NULL DEFAULT 0,
    snapshot_taken INTEGER NOT NULL DEFAULT 0,
    published_at TEXT,
    closed_at TEXT,
    protocol_message_id INTEGER,
    protocol_chat_id INTEGER,
    llm_mode TEXT,
    created_at TEXT NOT NULL
);
"""


def _make_old_db(path: Path) -> None:
    """База старой версии (без is_test) с данными реального прогона."""
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.execute(
        "INSERT INTO members(tg_user_id, display_name, username, name_variants, is_group_member,"
        " can_dm, registered_at) VALUES(?,?,?,?,1,1,?)",
        (249601025, "Гоша", "mush", '["Mush", "Гоша"]', "2026-11-11T10:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO sessions(cycle_start, cycle_end, state, created_at) VALUES(?,?,?,?)",
        (
            "2026-11-10T19:00:00+00:00",
            "2026-11-17T18:30:00+00:00",
            "collecting",
            "2026-11-10T19:00:05+00:00",
        ),
    )
    conn.commit()
    conn.close()


def test_m1_old_db_migrates_keeps_data(tmp_path):
    """Старая база: is_test добавлен, участники/сессии целы, active_session работает."""
    p = tmp_path / "real.db"
    _make_old_db(p)
    repo = Repo(connect(p))
    # колонка появилась
    cols = {r[1] for r in repo.conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "is_test" in cols
    # данные сохранились
    m = repo.get_member(249601025)
    assert m is not None and m.display_name == "Гоша"
    assert m.name_variants == ["Mush", "Гоша"]
    s = repo.active_session()
    assert s is not None and s.state.value == "collecting"
    assert s.is_test is False, "старые сессии — обычные (DEFAULT 0)"


def test_m2_migration_idempotent(tmp_path):
    """Повторное открытие базы не ломает её и не дублирует миграцию."""
    p = tmp_path / "real.db"
    _make_old_db(p)
    r1 = Repo(connect(p))
    r1.conn.close()
    r2 = Repo(connect(p))
    cols = {r[1] for r in r2.conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "is_test" in cols
    # одна колонка is_test (повторный ALTER не выполнялся)
    n = r2.conn.execute(
        "SELECT COUNT(*) FROM pragma_table_info('sessions') WHERE name='is_test'"
    ).fetchone()[0]
    assert n == 1
    assert r2.get_member(249601025) is not None


def test_m3_fresh_db_untouched(tmp_path):
    """Новая база миграция не портит (idempotent no-op)."""
    p = tmp_path / "new.db"
    repo = Repo(connect(p))
    cols = {r[1] for r in repo.conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "is_test" in cols
    assert repo.active_session() is None


def test_m4_backup_creates_copy(tmp_path):
    """backup_db: снимок существует и открывается; для отсутствующей базы None."""
    p = tmp_path / "real.db"
    assert backup_db(p) is None
    _make_old_db(p)
    bak = backup_db(p)
    assert bak is not None and bak.exists() and bak != p
    conn = sqlite3.connect(bak)
    n = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    conn.close()
    assert n == 1, "копия содержит данные"
    assert "backup-" in bak.name


def test_m5_backup_name_timestamped(tmp_path):
    """Имя копии содержит метку времени (повторные копии не затирают друг друга)."""
    p = tmp_path / "real.db"
    _make_old_db(p)
    b1 = backup_db(p)
    b2 = backup_db(p)
    assert b1 != b2, "повторная копия не перезаписала первую"
