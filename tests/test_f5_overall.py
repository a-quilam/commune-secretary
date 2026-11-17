"""Группа F5: общая проверка (ТЗ F5).

- миграция СТАРОЙ базы (без analysis_runs/unverified_items/protocol_reports)
  поднимается обычными стартовыми миграциями, данные целы, повтор идемпотентен;
- полный сценарий на MockLLM замыкается: анализ -> /protocol -> ответы,
  без единого сетевого вызова и без платных запросов;
- обязательные таблицы/индексы новой схемы существуют.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from commune_secretary.clock import msk
from commune_secretary.domain import Category, Status
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from tests.fake_env import make_message
from tests.test_a2_analysis import CHAT, SAMPLE, THREAD, TUE_ANALYSIS
from tests.test_m_migration import _make_old_db
from tests.test_s_release import make_app, register

ADMIN = 5001
USER = 5002


def _make_old_db_with_questions(path: Path) -> None:
    """Старая база + вопросы/ответы, как после рабочей недели v0.1.0."""
    _make_old_db(path)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            local_no INTEGER NOT NULL,
            source_anchor TEXT NOT NULL,
            source_text TEXT NOT NULL,
            category TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'no_answer',
            not_task INTEGER NOT NULL DEFAULT 0,
            version INTEGER NOT NULL DEFAULT 1,
            assignee_id INTEGER,
            assignee_name TEXT,
            owner_guess TEXT,
            owner_confidence REAL,
            llm_notes TEXT,
            reported_state TEXT,
            decision_state TEXT,
            due_date TEXT,
            comment TEXT,
            answered_at TEXT,
            forward_history TEXT,
            name_request_id INTEGER,
            created_at TEXT,
            updated_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO questions(session_id, local_no, source_anchor, source_text, category,"
        " status, not_task, version, created_at, updated_at)"
        " VALUES(1,1,'block:1','Нужно купить хлеб — Гоша.','task','done',0,1,"
        " '2026-11-11T10:00:00+00:00','2026-11-11T11:00:00+00:00')"
    )
    conn.commit()
    conn.close()


# ==== F5-01: миграция старой базы без новых таблиц ====


def test_f5_01_old_db_migrates_new_tables(tmp_path) -> None:
    p = tmp_path / "old.db"
    _make_old_db_with_questions(p)
    repo = Repo(connect(p))
    tables = {
        r[0]
        for r in repo.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    for t in ("analysis_runs", "unverified_items", "protocol_reports", "update_queue"):
        assert t in tables, f"таблица {t} создана стартовой миграцией"
    # данные целы
    qs = repo.list_questions(1)
    assert len(qs) == 1 and qs[0].source_text == "Нужно купить хлеб — Гоша."
    assert qs[0].status is Status.DONE, "старые ответы/статусы сохранены"
    assert repo.get_member(249601025).username == "mush"


def test_f5_01b_preserves_analysis_attempt_label(tmp_path) -> None:
    """Миграция не трогает прежние отметки попытки анализа (ТЗ E3)."""
    p = tmp_path / "old2.db"
    _make_old_db(p)
    conn = sqlite3.connect(p)
    conn.execute("INSERT INTO meta(key,value) VALUES('analysis_attempt:1','2026-11-17T09:00:00+00:00')")
    conn.commit()
    conn.close()
    repo = Repo(connect(p))
    assert repo.meta_get("analysis_attempt:1") == "2026-11-17T09:00:00+00:00"


def test_f5_01b2_migration_normalizes_legacy_usernames(tmp_path) -> None:
    """Старая база с «@Name»: миграция приводит username к единому виду (B1/B5)."""
    p = tmp_path / "old_norm.db"
    _make_old_db(p)
    conn = sqlite3.connect(p)
    conn.execute(
        "INSERT INTO members(tg_user_id, display_name, username, name_variants,"
        " is_group_member, can_dm, registered_at) VALUES"
        " (777,'Alice','@Alice','[]',1,1,'2026-11-11T10:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    repo = Repo(connect(p))
    m = repo.get_member(777)
    assert m.username == "alice", "ведущий @ убран"
    # поиск единым нормализатором находит запись
    assert repo.get_member_by_username("ALICE").tg_user_id == 777
    assert repo.get_member_by_username("@Alice").tg_user_id == 777
    # повторное открытие ничего не меняет (идемпотентно)
    r2 = Repo(connect(p))
    assert r2.get_member(777).username == "alice"


def test_f5_01c_migration_idempotent(tmp_path) -> None:
    p = tmp_path / "old3.db"
    _make_old_db_with_questions(p)
    r1 = Repo(connect(p))
    r1.conn.close()
    r2 = Repo(connect(p))
    assert len(r2.list_questions(1)) == 1
    assert r2.get_member(249601025).username == "mush"


# ==== F5-02: индексы новой схемы ====


def test_f5_02_indexes_exist(tmp_path) -> None:
    repo = Repo(connect(tmp_path / "fresh.db"))
    idx = {
        r[0]
        for r in repo.conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    assert "idx_members_username" in idx, "нормализованный поиск участников (ТЗ B5)"
    assert "idx_analysis_runs_session" in idx
    assert "idx_unverified_session" in idx


# ==== F5-03: полный сценарий на MockLLM без сети ====


async def test_f5_03_full_mock_flow(tmp_path, monkeypatch) -> None:
    """Анализ -> /protocol -> ответы: сеть не открывается, всё детерминировано."""
    import socket

    def _boom(*_a, **_kw):
        raise AssertionError("тест не должен выходить в сеть")

    monkeypatch.setattr(socket.socket, "connect", _boom)

    app, repo, clock, api = make_app(tmp_path, admin_user_id=ADMIN, llm=MockLLM())
    register(repo, ADMIN, "Ян")
    register(repo, USER, "Влад")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(
        make_message(SAMPLE, user_id=USER, chat_id=CHAT, thread_id=THREAD, message_id=200)
    )
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    assert repo.get_session(sid).analysis_done is True
    assert repo.list_questions(sid), "вопросы созданы MockLLM"
    # ручной протокол работает без LLM
    await app.handle_update(
        make_message("/protocol", user_id=ADMIN, chat_id=CHAT, thread_id=THREAD,
                     message_id=700, update_id=770001)
    )
    rep = repo.get_protocol_report(sid)
    assert rep is not None and rep["document"]
    # ответ участника попадает в документ при повторной публикации
    q = repo.list_questions(sid)[0]
    repo.update_question(q.id, status=Status.DONE, comment="готово")
    await app.handle_update(
        make_message("/protocol", user_id=ADMIN, chat_id=CHAT, thread_id=THREAD,
                     message_id=701, update_id=770002)
    )
    assert "готово" in repo.get_protocol_report(sid)["document"]


# ==== F5-04: MockLLM не требует сети и воспроизводим ====


async def test_f5_04_mockllm_deterministic() -> None:
    llm = MockLLM()
    text = "════════ MESSAGE 1 ════════\n1. Нужно купить хлеб — Ян.\n"
    from commune_secretary.llm.base import MemberRef

    refs = [MemberRef(tg_user_id=1, display_name="Ян", all_names=["Ян"])]
    r1 = await llm.analyze_protocol(text, refs)
    r2 = await llm.analyze_protocol(text, refs)
    assert [i.quote for i in r1.items] == [i.quote for i in r2.items]
    assert r1.items[0].category is Category.TASK
    assert llm.mode == "mock", "MockLLM не ходит в сеть по определению"


# ==== F5-05: сессионная очистка после закрытия ====


def test_f5_05_session_purge_removes_analysis_data(tmp_path) -> None:
    """После подтверждённой доставки данные закрытой сессии не переживают очистку."""
    p = tmp_path / "purge.db"
    repo = Repo(connect(p))
    from commune_secretary.domain import SessionState

    s = repo.create_session(
        msk(2026, 1, 6, 22, 0), msk(2026, 1, 13, 21, 30), SessionState.CLOSED, msk(2026, 1, 13, 21, 35)
    )
    repo.conn.execute(
        "INSERT INTO analysis_runs(session_id, trigger_kind, started_at, state) VALUES(?,?,?,'complete')",
        (s.id, "automatic", "2026-01-13T09:00:00+00:00"),
    )
    repo.conn.execute(
        "INSERT INTO unverified_items(session_id, quote, reason, created_at) VALUES(?,?,?,?)",
        (s.id, "q", "r", "2026-01-13T09:00:00+00:00"),
    )
    repo.conn.commit()
    # новая активная сессия
    keep = repo.create_session(
        msk(2026, 1, 13, 22, 0), msk(2026, 1, 20, 21, 30), SessionState.AWAITING_PROTOCOL,
        msk(2026, 1, 13, 22, 0),
    )
    # эмулируем очистку из scheduler.purge_finished_sessions (без приложения)
    from commune_secretary.scheduler import SessionFlow

    flow = SessionFlow.__new__(SessionFlow)
    flow.repo = repo
    flow.purge_finished_sessions(keep.id)
    assert repo.count_unverified_items(s.id) == 0
    assert repo.list_analysis_runs(s.id) == []
    assert repo.get_session(s.id) is None
