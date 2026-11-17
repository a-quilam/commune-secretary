"""Группа F2: username и миграция дублей участников (ТЗ F2, часть B).

Проверки: `@Alice`/`alice`/`ALICE` — один нормализованный username;
отрицательная запись + существующая реальная; `/start` до и после добавления
администратором; повторное добавление; изменение регистра; изменение username;
два разных реальных Telegram ID с конфликтующим username; архивный участник;
сохранение `can_dm`; сохранение задач и ответов после миграции; повторный
запуск миграции; две одновременные попытки добавления.

Только синтетические идентификаторы и никнеймы.
"""

from __future__ import annotations

import asyncio
import pathlib

from commune_secretary import roster
from commune_secretary.clock import msk
from commune_secretary.domain import Member, MembershipState, Status
from commune_secretary.storage import Repo, connect, migrate_duplicate_members
from tests.test_s_release import make_app, private_start

AT = msk(2026, 1, 6, 12, 0)


class _Clock:
    def now(self):
        return AT


def _repo(tmp_path: pathlib.Path) -> Repo:
    return Repo(connect(tmp_path / "f2.db"))


def _start(uid: int, username: str | None, update_id: int) -> dict:
    upd = private_start(uid, update_id)
    if username is not None:
        upd["message"]["from"]["username"] = username
    return upd


def _add(repo: Repo, username: str):
    return asyncio.run(roster.add_member_by_username(repo, None, _Clock(), username))


# ==== F2-01: @Alice / alice / ALICE — один нормализованный username ====


def test_f2_01_case_and_at_are_one_username() -> None:
    from commune_secretary.domain import normalize_username

    assert normalize_username("@Alice") == "alice"
    assert normalize_username("alice") == "alice"
    assert normalize_username("ALICE") == "alice"
    assert normalize_username("  @ALICE ") == "alice"


def test_f2_01b_repeated_add_is_one_record(tmp_path) -> None:
    repo = _repo(tmp_path)
    m1, c1 = _add(repo, "Alice")
    m2, c2 = _add(repo, "@ALICE")
    m3, c3 = _add(repo, " alice ")
    assert c1 == "created" and c2 == c3 == "exists"
    assert m1.tg_user_id == m2.tg_user_id == m3.tg_user_id
    assert len(repo.find_members_by_username("ALICE")) == 1
    assert repo.get_member_by_username("@Alice").username == "alice"


# ==== F2-02: отрицательная запись + существующая реальная ====


def test_f2_02_real_and_synth_merge(tmp_path) -> None:
    repo = _repo(tmp_path)
    synth, code = _add(repo, "alice")
    assert code == "created" and synth.tg_user_id < 0
    repo.upsert_member(
        Member(tg_user_id=777, display_name="Alice Real", username="alice",
               membership_state=MembershipState.ACTIVE),
        AT,
    )
    n = migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    assert n == 1
    members = repo.list_members()
    ids = [m.tg_user_id for m in members]
    assert 777 in ids and synth.tg_user_id not in ids, "синтетический дубль удалён"
    assert repo.get_member(777).username == "alice"


# ==== F2-03/F2-04: /start до и после добавления администратором ====


async def test_f2_03_start_before_admin_add_then_bind(tmp_path) -> None:
    app, repo, _clock, _api = make_app(tmp_path)
    # пользователь регистрируется сам (без предварительного добавления)
    await app.handle_update(_start(9002, "bobbybob", 50002))
    m = repo.get_member(9002)
    assert m is not None and m.membership_state is MembershipState.PENDING
    # админ добавляет его по username — дубля нет, тот же id
    existing, code = await roster.add_member_by_username(repo, None, _Clock(), "bobbybob")
    assert code == "exists" and existing.tg_user_id == 9002


async def test_f2_04_start_after_admin_add_binds(tmp_path) -> None:
    app, repo, _clock, _api = make_app(tmp_path)
    pending, code = await roster.add_member_by_username(repo, None, _Clock(), "ALICE")
    assert code == "created" and pending.tg_user_id < 0
    await app.handle_update(_start(9001, "alice", 50001))
    m = repo.get_member(9001)
    assert m is not None and m.username == "alice"
    assert m.membership_state is MembershipState.ACTIVE, "/start завершает привязку — допуск"
    assert repo.get_member(pending.tg_user_id) is None, "синтетическая запись заменена"


# ==== F2-05: изменение регистра ====


def test_f2_05_case_change_no_new_record(tmp_path) -> None:
    repo = _repo(tmp_path)
    m1, _ = _add(repo, "carol")
    m2, code = _add(repo, "CAROL")
    assert code == "exists" and m1.tg_user_id == m2.tg_user_id


# ==== F2-06: изменение username ====


async def test_f2_06_username_change_updates_row(tmp_path) -> None:
    app, repo, _clock, _api = make_app(tmp_path)
    await app.handle_update(_start(9002, "oldnick", 50002))
    await app.handle_update(_start(9002, "newnick", 50003))
    m = repo.get_member(9002)
    assert m.username == "newnick"
    assert repo.get_member_by_username("oldnick") is None, "старый ник не остаётся привязанным"
    assert repo.get_member_by_username("newnick").tg_user_id == 9002


# ==== F2-07: два реальных ID с конфликтующим username ====


def test_f2_07_two_real_ids_not_merged(tmp_path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_member(Member(tg_user_id=111, display_name="A", username="shared",
                              membership_state=MembershipState.ACTIVE), AT)
    repo.upsert_member(Member(tg_user_id=222, display_name="B", username="shared",
                              membership_state=MembershipState.ACTIVE), AT)
    n = migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    assert n == 0, "конфликт реальных Telegram ID НЕ сливается (ТЗ B2)"
    ids = sorted(m.tg_user_id for m in repo.list_members())
    assert ids == [111, 222], "обе реальные записи сохранены нетронутыми"


# ==== F2-08: архивный участник ====


async def test_f2_08_archived_member(tmp_path) -> None:
    app, repo, clock, _api = make_app(tmp_path)
    from commune_secretary.domain import Member, normalize_username
    from tests.test_s_release import register

    register(repo, 555, "Архивный", state=MembershipState.ACTIVE)
    assert await roster.archive_member(repo, clock, 555) is True
    assert repo.get_member(555).membership_state is MembershipState.ARCHIVED
    # повторное архивирование — не переход
    assert await roster.archive_member(repo, clock, 555) is False
    # архивный не попадает в список активных (не участвует в опросах)
    assert 555 not in [m.tg_user_id for m in repo.list_active_members()]
    # Архивный НЕ реактивируется ни /start, ни слиянием синтетического дубля.
    await app.handle_update(_start(555, "arch555", 50555))
    assert repo.get_member(555).membership_state is MembershipState.ARCHIVED, (
        "/start не должен реактивировать архивного"
    )
    # синтетический дубль с тем же username + реальный архивный: слияние не
    # возвращает доступ (утраченные права не восстанавливаются автоматически)
    synth = Member(tg_user_id=-9, display_name="Архивный",
                   username=normalize_username("arch555") or "arch555",
                   membership_state=MembershipState.PENDING)
    repo.upsert_member(synth, clock.now())
    from commune_secretary.storage import migrate_duplicate_members

    migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    assert repo.get_member(555).membership_state is MembershipState.ARCHIVED, (
        "слияние не реактивирует архивного"
    )
    assert repo.get_member(-9) is None, "синтетический дубль удалён"


# ==== F2-09: сохранение can_dm ====


def test_f2_09_can_dm_preserved_on_merge(tmp_path) -> None:
    repo = _repo(tmp_path)
    synth, _ = _add(repo, "dana")
    repo.set_member_dm_ok(synth.tg_user_id, True)  # была успешная личная отправка
    repo.upsert_member(Member(tg_user_id=888, display_name="Dana", username="dana",
                              membership_state=MembershipState.PENDING, can_dm=False), AT)
    migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    m = repo.get_member(888)
    assert m.can_dm is True, "can_dm=1 не понижается при слиянии"
    assert m.membership_state is MembershipState.ACTIVE, "PENDING+addr->ACTIVE"


# ==== F2-10: сохранение задач и ответов после миграции ====


def test_f2_10_tasks_and_answers_survive_migration(tmp_path) -> None:
    repo = _repo(tmp_path)
    synth, _ = _add(repo, "erin")
    session = repo.create_session(
        msk(2026, 1, 6, 22, 0), msk(2026, 1, 13, 21, 30),
        __import__("commune_secretary.domain", fromlist=["SessionState"]).SessionState.COLLECTING,
        AT,
    )
    from commune_secretary.domain import Category

    qid = repo.insert_question(session.id, 1, "block:1", "Пункт", Category.TASK,
                               synth.tg_user_id, "erin")
    repo.update_question(qid, status=Status.DONE, comment="сделано")
    # реальная запись с тем же username появляется позже — миграция сливает
    repo.upsert_member(Member(tg_user_id=999, display_name="Erin", username="erin",
                              membership_state=MembershipState.ACTIVE), AT)
    migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    q = repo.get_question(qid)
    assert q is not None
    assert q.assignee_id == 999, "назначение переадресовано на реальную запись"
    assert q.status is Status.DONE and q.comment == "сделано", "ответ участника сохранён"


# ==== F2-11: повторный запуск миграции ====


def test_f2_11_migration_idempotent(tmp_path) -> None:
    repo = _repo(tmp_path)
    _add(repo, "frank")
    repo.upsert_member(Member(tg_user_id=321, display_name="Frank", username="frank",
                              membership_state=MembershipState.ACTIVE), AT)
    first = migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    second = migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    assert first == 1 and second == 0, "повторный запуск состояние не меняет"
    assert [m.tg_user_id for m in repo.list_members()] == [321]


def test_f2_11c_dedup_uses_username_normalizer_not_name(tmp_path) -> None:
    """Дедуп группирует по normalize_username, а НЕ по нормализатору имён (ё->е).

    Разные username «елка»/«ёлка» — это РАЗНЫЕ идентификаторы и НЕ сливаются;
    иначе была бы потеряна чужая запись (ТЗ B1/B5: единый нормализатор).
    """
    repo = _repo(tmp_path)
    repo.upsert_member(Member(tg_user_id=-1, display_name="Елка-synth", username="елка",
                              membership_state=MembershipState.PENDING), AT)
    repo.upsert_member(Member(tg_user_id=-2, display_name="Ёлка-synth", username="ёлка",
                              membership_state=MembershipState.PENDING), AT)
    n = migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    assert n == 0, "разные username не сливаются"
    assert sorted(m.tg_user_id for m in repo.list_members()) == [-2, -1]


def test_f2_11b_two_synth_only_keep_earliest(tmp_path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_member(Member(tg_user_id=-1, display_name="Early", username="bob",
                              membership_state=MembershipState.PENDING), msk(2026, 1, 6, 10, 0))
    repo.upsert_member(Member(tg_user_id=-2, display_name="Late", username="bob",
                              membership_state=MembershipState.PENDING, can_dm=True,
                              name_variants=["B"]), msk(2026, 1, 6, 11, 0))
    n = migrate_duplicate_members(repo.conn)
    repo.conn.commit()
    assert n == 1
    remaining = repo.list_members()
    assert len(remaining) == 1 and remaining[0].tg_user_id == -1, "оставлена самая ранняя"
    assert remaining[0].can_dm is True and "Late" in remaining[0].name_variants


# ==== F2-12: две одновременные попытки добавления ====


async def test_f2_12_concurrent_add_is_single(tmp_path) -> None:
    """Два РЕАЛЬНО параллельных добавления (разные соединения) — одна запись.

    Транзакционная гарантия B5: SELECT+INSERT внутри BEGIN IMMEDIATE, поэтому
    даже при гонке двух подключений к файлу БД создаётся ровно одна PENDING-
    запись, а второй вызов возвращает существующую.
    """
    import threading

    db = tmp_path / "race.db"
    Repo(connect(db))  # создать схему
    results: list[tuple] = []
    barrier = threading.Barrier(2)

    def worker(username: str) -> None:
        local = Repo(connect(db))
        barrier.wait()  # оба потока стартуют одновременно
        res = asyncio.run(roster.add_member_by_username(local, None, _Clock(), username))
        local.conn.close()
        results.append(res)

    threads = [threading.Thread(target=worker, args=(u,)) for u in ("grace", "GRACE")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    codes = sorted(code for _m, code in results)
    assert codes == ["created", "exists"], f"ровно одна запись создана: {codes}"
    ids = {m.tg_user_id for m, _c in results}
    assert len(ids) == 1, "обе попытки указывают на одну запись"
    check = Repo(connect(db))
    assert len(check.find_members_by_username("grace")) == 1, "в БД одна запись"


# ==== F2-13: индекс нормализованного поиска (ТЗ B5) ====


def test_f2_13_normalized_lookup_index_exists(tmp_path) -> None:
    repo = _repo(tmp_path)
    names = {
        r[0]
        for r in repo.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }
    assert "idx_members_username" in names, "индекс для нормализованного поиска существует"
