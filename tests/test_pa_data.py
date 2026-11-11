"""Пакет A «данные и миграции»: тесты хранения для UX v2.

Группа PA:
- миграции (старая база, идемпотентность, копия рабочей базы);
- состояния членства ACTIVE/PENDING/ARCHIVED;
- pending-участники с синтетическим id и привязка к реальному Telegram ID;
- запросы распознавания имён (UI-17) и атомарный первый ответ;
- ожидающие username;
- новые формы callback_data и normalize_username.

Проверяется РЕЗУЛЬТАТ (состояние БД), не отсутствие исключений.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from commune_secretary.domain import (
    CODE_OF,
    STATUS_CODES,
    CallbackParseError,
    Category,
    Member,
    MembershipState,
    RequestState,
    Status,
    cb_status,
    decode_cb,
    normalize_username,
)
from commune_secretary.storage import Repo, backup_db, connect

AT = datetime(2026, 1, 7, 12, 0, tzinfo=UTC)

# Старая схема (до пакета A): members без membership_state, sessions без
# personal_reminder_sent, questions без name_request_id, без новых таблиц.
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
    published_at TEXT,
    closed_at TEXT,
    protocol_message_id INTEGER,
    protocol_chat_id INTEGER,
    llm_mode TEXT,
    created_at TEXT NOT NULL
);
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
"""


def _make_old_db(path: Path) -> None:
    """База старой версии с данными: член, сессия, вопрос (сценарий A14)."""
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.execute(
        """INSERT INTO members(tg_user_id, display_name, username, name_variants,
               is_group_member, can_dm, registered_at)
           VALUES(?,?,?,?,1,1,?)""",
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
    conn.execute(
        """INSERT INTO questions(session_id, local_no, source_anchor, source_text, category,
               assignee_id, assignee_name, owner_guess, created_at)
           VALUES(1, 1, 'block:1', 'Ремонт крыши — Гоша', 'task', 249601025, 'Гоша', 'Гоша',
               '2026-11-11T10:05:00+00:00')""",
    )
    conn.commit()
    conn.close()


def _table_names(repo: Repo) -> set[str]:
    rows = repo.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r["name"] for r in rows}


# ==== 1-3. Миграции ====


def test_pa1_fresh_db_has_new_tables_and_columns(tmp_repo: Repo):
    """Свежая БД: новые таблицы существуют, у members есть membership_state."""
    tables = _table_names(tmp_repo)
    assert {"name_requests", "name_request_recipients", "pending_usernames"} <= tables
    mcols = {r[1] for r in tmp_repo.conn.execute("PRAGMA table_info(members)")}
    assert "membership_state" in mcols
    scols = {r[1] for r in tmp_repo.conn.execute("PRAGMA table_info(sessions)")}
    assert "personal_reminder_sent" in scols
    qcols = {r[1] for r in tmp_repo.conn.execute("PRAGMA table_info(questions)")}
    assert "name_request_id" in qcols


def test_pa2_old_db_migrates_keeps_data(tmp_path: Path):
    """Старая база: новые колонки появились, данные целы (A14), state='active'."""
    p = tmp_path / "old.db"
    _make_old_db(p)
    repo = Repo(connect(p))
    m = repo.get_member(249601025)
    assert m is not None
    assert m.display_name == "Гоша"
    assert m.name_variants == ["Mush", "Гоша"]
    assert m.membership_state == MembershipState.ACTIVE
    s = repo.get_session(1)
    assert s is not None and s.state.value == "collecting"
    q = repo.get_question(1)
    assert q is not None
    assert q.source_text == "Ремонт крыши — Гоша"
    assert q.assignee_id == 249601025
    assert q.name_request_id is None
    # новые таблицы созданы
    assert {"name_requests", "name_request_recipients", "pending_usernames"} <= _table_names(repo)


def test_pa3_migration_idempotent(tmp_path: Path):
    """Повторный connect() той же БД не меняет схему и данные (S14-уровень)."""
    p = tmp_path / "old.db"
    _make_old_db(p)
    r1 = Repo(connect(p))
    schema_before = r1.conn.execute(
        "SELECT type, name, sql FROM sqlite_master ORDER BY name"
    ).fetchall()
    member_before = r1.get_member(249601025)
    r1.conn.close()

    r2 = Repo(connect(p))
    schema_after = r2.conn.execute(
        "SELECT type, name, sql FROM sqlite_master ORDER BY name"
    ).fetchall()
    assert [(r["type"], r["name"], r["sql"]) for r in schema_after] == [
        (r["type"], r["name"], r["sql"]) for r in schema_before
    ]
    # каждая новая колонка ровно одна (повторный ALTER не выполнялся)
    for table, col in (
        ("members", "membership_state"),
        ("sessions", "personal_reminder_sent"),
        ("questions", "name_request_id"),
        ("sessions", "is_test"),
    ):
        n = r2.conn.execute(
            "SELECT COUNT(*) FROM pragma_table_info(?) WHERE name=?", (table, col)
        ).fetchone()[0]
        assert n == 1, f"{table}.{col}"
    m = r2.get_member(249601025)
    assert m is not None and m.display_name == member_before.display_name


def test_pa16_migration_of_copy_of_real_db(tmp_path: Path):
    """Миграция КОПИИ существующей рабочей базы (A12).

    Если data/secretary.db есть — копируем и открываем копию. Если нет —
    создаём старую БД вручную по старой схеме и прогоняем тот же сценарий
    (тест всегда работает, без pytest.skip).
    """
    src = Path("data/secretary.db")
    p = tmp_path / "copy.db"
    if src.exists():
        shutil.copy(src, p)
        repo = Repo(connect(p))
        # строки members/sessions сохранились
        n_members = repo.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
        n_sessions = repo.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assert n_members >= 1, "строки members пропали при миграции"
        assert n_sessions >= 1, "строки sessions пропали при миграции"
    else:
        _make_old_db(p)
        repo = Repo(connect(p))
        assert repo.get_member(249601025) is not None
        assert repo.get_session(1) is not None
    # таблицы/колонки на месте в обоих случаях
    assert {"name_requests", "name_request_recipients", "pending_usernames"} <= _table_names(repo)
    mcols = {r[1] for r in repo.conn.execute("PRAGMA table_info(members)")}
    assert "membership_state" in mcols
    scols = {r[1] for r in repo.conn.execute("PRAGMA table_info(sessions)")}
    assert "personal_reminder_sent" in scols
    qcols = {r[1] for r in repo.conn.execute("PRAGMA table_info(questions)")}
    assert "name_request_id" in qcols
    # миграционная копия не портит оригинал данных: member читается
    for m in repo.list_members():
        assert m.membership_state == MembershipState.ACTIVE


# ==== 4. Состояния членства ====


def _member(uid: int, name: str, username: str | None = None) -> Member:
    return Member(
        tg_user_id=uid,
        display_name=name,
        username=username,
        is_group_member=True,
        can_dm=True,
    )


def test_pa4_member_state_filters(tmp_repo: Repo):
    """set_member_state / list_active_members / list_members(state=...)."""
    repo = tmp_repo
    repo.upsert_member(_member(1, "Ян", "yan"), AT)
    repo.upsert_member(_member(2, "Влад", "vlad"), AT)
    repo.upsert_member(_member(3, "Яся", "yasya"), AT)
    repo.set_member_state(2, MembershipState.ARCHIVED, AT)
    repo.set_member_state(3, MembershipState.PENDING, AT)

    # список без аргумента — прежнее поведение: все, сортировка display_name NOCASE
    # («Влад» < «Ян» < «Яся»)
    assert [m.tg_user_id for m in repo.list_members()] == [2, 1, 3]
    assert [m.tg_user_id for m in repo.list_members(MembershipState.ACTIVE)] == [1]
    assert [m.tg_user_id for m in repo.list_members(MembershipState.ARCHIVED)] == [2]
    assert [m.tg_user_id for m in repo.list_members(MembershipState.PENDING)] == [3]

    active = repo.list_active_members()
    assert [m.tg_user_id for m in active] == [1]
    # state в БД записан
    raw = repo.conn.execute("SELECT membership_state FROM members WHERE tg_user_id=2").fetchone()[0]
    assert raw == "archived"


def test_pa4b_list_active_excludes_synthetic_ids(tmp_repo: Repo):
    """PENDING с синтетическим отрицательным id не попадает в list_active_members."""
    repo = tmp_repo
    repo.create_pending_member("@newcomer", "Новичок", AT)
    repo.upsert_member(_member(9, "Ян", "yan"), AT)
    assert [m.tg_user_id for m in repo.list_active_members()] == [9]


# ==== 5-6. Pending-участники и привязка ====


def test_pa5_create_pending_member_synthetic_id(tmp_repo: Repo):
    """Синтетический отрицательный id; повтор — та же запись, без дубля."""
    repo = tmp_repo
    p1 = repo.create_pending_member("@Vasya", "Вася", AT)
    assert p1.tg_user_id == -1
    assert p1.membership_state == MembershipState.PENDING
    assert p1.username == "vasya"
    p2 = repo.create_pending_member("vasya", "Вася (повтор)", AT)
    assert p2.tg_user_id == -1, "дубль по username не создаётся"
    assert repo.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1
    p3 = repo.create_pending_member("@Petya", "Петя", AT)
    assert p3.tg_user_id == -2, "счётчик растёт"
    # состояние в БД
    raw = repo.conn.execute("SELECT membership_state FROM members WHERE tg_user_id=-2").fetchone()[
        0
    ]
    assert raw == "pending"


def test_pa6_bind_member(tmp_repo: Repo):
    """Привязка: реальный id находит, синтетический — нет; занятый id отклонён."""
    repo = tmp_repo
    p = repo.create_pending_member("@Vasya", "Вася", AT)
    repo.upsert_member(_member(777, "Друг"), AT)
    bound = repo.bind_member(p, 501, AT)
    assert bound is not None
    assert bound.tg_user_id == 501
    assert bound.display_name == "Вася"
    assert bound.username == "vasya"
    # состояние сохраняется при привязке (меняется явно, не автоматически)
    assert bound.membership_state == MembershipState.PENDING
    assert repo.get_member(-1) is None, "старый синтетический id больше не находит"
    assert repo.get_member(501) is not None
    assert repo.get_member_by_username("vasya").tg_user_id == 501

    # bind к занятому id не выполняется: запись 777 не перезаписывается
    p2 = repo.create_pending_member("@Zina", "Зина", AT)
    assert p2.tg_user_id == -2
    result = repo.bind_member(p2, 777, AT)
    assert result is None, "занятый реальный id — отказ без мутаций"
    assert repo.get_member(777).display_name == "Друг"
    assert repo.get_member(-2) is not None, "pending-запись осталась на месте"
    # пустых дублей нет
    assert repo.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 3


def test_pa6b_upsert_preserves_state_and_roundtrip(tmp_repo: Repo):
    """Roundtrip Member с membership_state; upsert НЕ сбрасывает state (п.15)."""
    repo = tmp_repo
    m = Member(
        tg_user_id=42,
        display_name="Мяу",
        username="meow",
        name_variants=["Мурзик"],
        is_group_member=True,
        can_dm=False,
        membership_state=MembershipState.PENDING,
    )
    repo.upsert_member(m, AT)
    got = repo.get_member(42)
    assert got.membership_state == MembershipState.PENDING
    assert got.name_variants == ["Мурзик"]
    # другой агент уточняет профиль: state не трогается
    repo.upsert_member(Member(tg_user_id=42, display_name="Мяу", username="meow"), AT)
    got2 = repo.get_member(42)
    assert got2.membership_state == MembershipState.PENDING, (
        "upsert не должен перетирать membership_state"
    )
    assert got2.can_dm is False, "upsert не должен перетирать can_dm"
    # явная смена работает
    repo.set_member_state(42, MembershipState.ACTIVE, AT)
    assert repo.get_member(42).membership_state == MembershipState.ACTIVE
    # get_member_by_username — среди любых состояний
    assert repo.get_member_by_username("meow") is not None


# ==== 7-10. Запросы распознавания имён ====


def test_pa7_name_request_unique_per_session(tmp_repo: Repo):
    """create → find → повтор НЕ создаёт дубль; в другой сессии — создаёт."""
    repo = tmp_repo
    rid, created = repo.create_name_request(10, "лёха", "Лёха", AT, [1, 2, 3])
    assert created is True
    assert repo.find_name_request(10, "лёха").id == rid
    # повтор (в т.ч. с иным написанием/регистром) — тот же запрос
    rid2, created2 = repo.create_name_request(10, "ЛЕХА", "Лёха", AT, [2])
    assert created2 is False and rid2 == rid
    rid3, created3 = repo.create_name_request(10, "лёха ", "Лёха", AT, [3])
    assert created3 is False and rid3 == rid
    # получатели исходного запроса не потерялись
    assert [r["user_id"] for r in repo.list_recipients(rid)] == [1, 2, 3]
    # другая сессия — новый запрос (§29.5)
    rid4, created4 = repo.create_name_request(11, "лёха", "Лёха", AT, [1])
    assert created4 is True and rid4 != rid
    assert len(repo.list_name_requests(10)) == 1
    assert len(repo.list_name_requests(11)) == 1


def test_pa7b_recipients_stored_waiting(tmp_repo: Repo):
    """Получатели записаны waiting, message_id None; замена набора работает."""
    repo = tmp_repo
    rid, _ = repo.create_name_request(10, "кто", "Кто", AT, [5, 6])
    recs = repo.list_recipients(rid)
    assert len(recs) == 2
    assert all(r["state"] == "waiting" and r["message_id"] is None for r in recs)
    assert all(r["request_id"] == rid for r in recs)
    # замена набора (для тестов)
    repo.set_request_recipients(rid, [7], AT)
    recs2 = repo.list_recipients(rid)
    assert [r["user_id"] for r in recs2] == [7]
    assert recs2[0]["state"] == "waiting"


def test_pa8_first_answer_wins(tmp_repo: Repo):
    """try_resolve_request: первый True, второй False; изменение ровно одно (I12)."""
    repo = tmp_repo
    rid, _ = repo.create_name_request(10, "лёха", "Лёха", AT, [1, 2, 3])
    # гонка: два вызова подряд
    first = repo.try_resolve_request(rid, RequestState.RESOLVED, 2, AT)
    second = repo.try_resolve_request(rid, RequestState.RESOLVED, 3, AT)
    assert first is True
    assert second is False, "второй ответ не должен менять данные"
    nr = repo.get_name_request(rid)
    assert nr.state == RequestState.RESOLVED
    assert nr.resolution_user_id == 2, "записан именно первый ответивший"
    assert nr.resolved_at is not None
    # сырая строка БД: ровно один переход
    raw = repo.conn.execute("SELECT state, resolution_user_id FROM name_requests").fetchall()
    assert len(raw) == 1
    assert raw[0]["state"] == "resolved" and raw[0]["resolution_user_id"] == 2
    # ответивший answered, остальные closed (кнопки отозваны на уровне данных)
    st = {r["user_id"]: r["state"] for r in repo.list_recipients(rid)}
    assert st == {1: "closed", 2: "answered", 3: "closed"}


def test_pa8b_first_answer_idempotent_repeat_update(tmp_repo: Repo):
    """Повтор update с тем же ответом не меняет принятое решение (I25)."""
    repo = tmp_repo
    rid, _ = repo.create_name_request(10, "лёха", "Лёха", AT, [1, 2])
    assert repo.try_resolve_request(rid, RequestState.RESOLVED, 1, AT) is True
    # тот же ответ повторно
    assert repo.try_resolve_request(rid, RequestState.RESOLVED, 1, AT) is False
    # другой ответ тоже отклонён
    assert repo.try_resolve_request(rid, RequestState.RESOLVED, 2, AT) is False
    nr = repo.get_name_request(rid)
    assert nr.resolution_user_id == 1 and nr.state == RequestState.RESOLVED


def test_pa8c_nobody_knows_closes_all_recipients(tmp_repo: Repo):
    """«Не знаю»/«никого из списка»: запрос закрыт без resolution_user_id (I14/I15)."""
    repo = tmp_repo
    rid, _ = repo.create_name_request(10, "лёха", "Лёха", AT, [1, 2])
    assert repo.try_resolve_request(rid, RequestState.RESOLVED, None, AT) is True
    nr = repo.get_name_request(rid)
    assert nr.state == RequestState.RESOLVED and nr.resolution_user_id is None
    assert {r["state"] for r in repo.list_recipients(rid)} == {"closed"}


def test_pa9_expire_open_requests(tmp_repo: Repo):
    """open→expired, waiting→closed; resolved не трогается (§29.6, I24)."""
    repo = tmp_repo
    rid_open, _ = repo.create_name_request(10, "аа", "АА", AT, [1, 2])
    rid_open2, _ = repo.create_name_request(10, "бб", "ББ", AT, [1])
    rid_resolved, _ = repo.create_name_request(10, "вв", "ВВ", AT, [1])
    repo.try_resolve_request(rid_resolved, RequestState.RESOLVED, 1, AT)
    # запрос другой сессии не должен быть затронут
    rid_other, _ = repo.create_name_request(11, "гг", "ГГ", AT, [1])

    n = repo.expire_open_requests(10, AT)
    assert n == 2, "закрыты только open-запросы ЭТОЙ сессии"
    assert repo.get_name_request(rid_open).state == RequestState.EXPIRED
    assert repo.get_name_request(rid_open2).state == RequestState.EXPIRED
    assert repo.get_name_request(rid_resolved).state == RequestState.RESOLVED
    assert repo.get_name_request(rid_other).state == RequestState.OPEN, "чужая сессия не затронута"
    st = {r["user_id"]: r["state"] for r in repo.list_recipients(rid_open)}
    assert st == {1: "closed", 2: "closed"}
    st_resolved = {r["user_id"]: r["state"] for r in repo.list_recipients(rid_resolved)}
    assert st_resolved == {1: "answered"}, "resolved-получателей не трогаем"
    # сессия 10 опустела; запрос другой сессии (rid_other) остался в очереди
    assert [x.id for x in repo.list_open_requests_for(1)] == [rid_other]


def test_pa10_user_queue(tmp_repo: Repo):
    """list_open_requests_for: только свои waiting+open, по порядку id (I21/I22)."""
    repo = tmp_repo
    r1, _ = repo.create_name_request(10, "аа", "АА", AT, [2, 1])
    r2, _ = repo.create_name_request(10, "бб", "ББ", AT, [2])
    r3, _ = repo.create_name_request(10, "вв", "ВВ", AT, [1])
    # пользователь 2: r1 и r2 (r3 не его)
    assert [x.id for x in repo.list_open_requests_for(2)] == [r1, r2]
    # пользователь 1: r1 и r3
    assert [x.id for x in repo.list_open_requests_for(1)] == [r1, r3]
    # closed-строка исключает из очереди: 1 ответил... нет — 2 ответил, у 1 closed
    repo.try_resolve_request(r1, RequestState.RESOLVED, 2, AT)
    assert [x.id for x in repo.list_open_requests_for(2)] == [r2]
    assert [x.id for x in repo.list_open_requests_for(1)] == [r3]
    # порядок по id возрастает
    ids = [x.id for x in repo.list_open_requests_for(1)]
    assert ids == sorted(ids)


# ==== 11. Связь вопросов с запросом ====


def test_pa11_link_questions(tmp_repo: Repo):
    """link_questions_to_request / list_questions_by_request (ORDER BY local_no)."""
    repo = tmp_repo
    rid, _ = repo.create_name_request(10, "лёха", "Лёха", AT, [1])
    q1 = repo.insert_question(10, 1, "block:1", "текст 1", Category.TASK, 1, "Ян", at=AT)
    q2 = repo.insert_question(10, 2, "block:2", "текст 2", Category.TASK, None, "Лёха", at=AT)
    q3 = repo.insert_question(10, 3, "block:3", "текст 3", Category.TASK, None, "Лёха", at=AT)
    repo.link_questions_to_request([q2, q3], rid)
    got = repo.list_questions_by_request(rid)
    assert [q.id for q in got] == [q2, q3], "по local_no, не по порядку связывания"
    assert all(q.source_text in ("текст 2", "текст 3") for q in got)
    # несвязанный вопрос не попал
    assert repo.list_questions_by_request(999) == []
    # update_question тоже умеет name_request_id
    repo.update_question(q1, name_request_id=rid)
    assert [q.id for q in repo.list_questions_by_request(rid)] == [q1, q2, q3]
    # перелинковка
    repo.link_questions_to_request([q2], 999)
    assert [q.id for q in repo.list_questions_by_request(rid)] == [q1, q3]
    # пустой список — no-op без ошибки
    repo.link_questions_to_request([], rid)


# ==== 12. Ожидающие username ====


def test_pa12_pending_usernames(tmp_repo: Repo):
    """add / list / find (I16)."""
    repo = tmp_repo
    pid = repo.add_pending_username(10, "@newguy", "Лёха", AT, request_id=7)
    row = repo.find_pending_username("newguy")
    assert row is not None
    assert row["id"] == pid
    assert row["norm_username"] == "newguy"
    assert row["raw_name"] == "Лёха"
    assert row["request_id"] == 7
    assert row["session_id"] == 10
    repo.add_pending_username(10, "second", "Кто", AT)
    repo.add_pending_username(11, "third", "Кто", AT)
    assert len(repo.list_pending_usernames()) == 3
    assert len(repo.list_pending_usernames(10)) == 2
    assert len(repo.list_pending_usernames(11)) == 1
    assert repo.find_pending_username("missing") is None


# ==== 13-14. callback_data и normalize_username ====


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("r7:pk5001", {"request": 7, "action": "pk", "arg": "5001"}),
        ("r7:nk", {"request": 7, "action": "nk", "arg": None}),
        ("r7:pg:1", {"request": 7, "action": "pg", "arg": "1"}),
        ("am", {"admin": "m", "arg": None}),
        ("ap:1", {"admin": "p", "arg": "1"}),
        ("ac5001", {"admin": "c", "arg": "5001"}),
        ("ax5001", {"admin": "x", "arg": "5001"}),
        ("ar5001", {"admin": "r", "arg": "5001"}),
        ("ad", {"admin": "d", "arg": None}),
        ("al", {"admin": "l", "arg": None}),
        ("ag:0", {"admin": "g", "arg": "0"}),
        ("ab", {"admin": "b", "arg": None}),
    ],
)
def test_pa13_new_callback_forms(data: str, expected: dict):
    assert decode_cb(data) == expected


@pytest.mark.parametrize(
    "data",
    [
        "r7:zz",  # неизвестное действие запроса
        "rz",  # неизвестное админ-действие
        "q1:1",  # обрывок q-формы
        "r7",  # обрывок r-формы
        "x1",  # неизвестный префикс
        "",
    ],
)
def test_pa13b_garbage_raises(data: str):
    with pytest.raises(CallbackParseError):
        decode_cb(data)


def test_pa13c_old_forms_still_work():
    assert decode_cb("mn") == {"screen": "mn"}
    assert decode_cb("qs") == {"screen": "qs"}
    assert decode_cb("hp") == {"screen": "hp"}
    assert decode_cb("rf") == {"screen": "rf"}
    assert decode_cb("nme") == {"screen": "nme"}
    assert decode_cb("q5:2:st:d") == {"qid": 5, "ver": 2, "action": "st", "arg": "d"}
    assert decode_cb("q5:2:fw:1") == {"qid": 5, "ver": 2, "action": "fw", "arg": "1"}
    assert decode_cb("q5:2:nx") == {"qid": 5, "ver": 2, "action": "nx", "arg": None}


def test_pa13d_status_code_w():
    """Новый код 'w' для Status.DISCUSSION; старые коды не тронуты."""
    assert STATUS_CODES["w"] == Status.DISCUSSION
    assert cb_status(Status.DISCUSSION) == "w"
    assert CODE_OF[Status.DONE] == "d"
    assert CODE_OF[Status.IN_PROGRESS] == "i"
    assert CODE_OF[Status.UNCHANGED] == "u"
    assert CODE_OF[Status.BLOCKED] == "b"
    assert CODE_OF[Status.NEEDS_DECISION] == "r"
    assert CODE_OF[Status.DISCUSSION] == "w"
    # selectable() не менялся (семантику уточнит пакет C)
    assert Status.DISCUSSION not in Status.selectable()
    assert STATUS_CODES["nt"] == "not_task"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("@Vasya", "vasya"),
        ("  @Имя ", "имя"),
        (None, None),
        ("", None),
        ("   ", None),
        ("NoAt", "noat"),
        ("@UPPER", "upper"),
    ],
)
def test_pa14_normalize_username(raw: str | None, expected: str | None):
    assert normalize_username(raw) == expected


# ==== 17-18. Индексы и backup ====


def test_pa17_indexes_exist(tmp_repo: Repo):
    """Новые индексы созданы (проверка через sqlite_master)."""
    names = {
        r["name"]
        for r in tmp_repo.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_name_requests_session" in names
    assert "idx_recipients_user" in names
    assert "idx_pending_usernames_username" in names
    assert "idx_questions_session" in names  # старые не потеряны


def test_pa18_backup_on_copy(tmp_path: Path):
    """backup_db на копии в tmp_path возвращает существующий путь != оригинала."""
    p = tmp_path / "work.db"
    _make_old_db(p)
    bak = backup_db(p)
    assert bak is not None
    assert bak.exists() and bak != p
    # повторный вызов не затирает первую копию
    bak2 = backup_db(p)
    assert bak2 is not None and bak2 != bak and bak2.exists()
