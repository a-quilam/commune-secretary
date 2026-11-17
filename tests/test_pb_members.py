"""Пакет B «участники и распознавание» (UX v2 §38): matcher/registration/roster/recognize.

Группа I (§46, I01–I18, I25) + M-уровень roster + registration-сценарии
(M01/M03/M05/M06-уровень). Проверяется РЕЗУЛЬТАТ (состояние БД/результатов),
не отсутствие исключений. Без сети, без datetime.now, случайности — с seed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from commune_secretary import recognize, roster
from commune_secretary.domain import (
    Category,
    Member,
    MembershipState,
    NameRequest,
    RequestState,
    Status,
)
from commune_secretary.matcher import match_name
from commune_secretary.storage import Repo, connect
from commune_secretary.tg import registration
from tests.fake_env import FakeApi

AT = datetime(2026, 1, 7, 12, 0, tzinfo=UTC)
SESSION = 10


# ==== вспомогательные ====


@dataclass
class _Clock:
    """Минимальные часы для roster/recognize (время фиксировано)."""

    _now: datetime = AT

    def now(self) -> datetime:
        return self._now


@dataclass
class _Settings:
    """Простой namespace вместо Settings (config.py не меняется)."""

    target_chat_id: int | None = -1002000
    target_thread_id: int | None = 55
    require_admin_approval: bool = False


def _active(uid: int, name: str, username: str | None = None, **kw) -> Member:
    m = Member(
        tg_user_id=uid,
        display_name=name,
        username=username,
        is_group_member=True,
        can_dm=True,
    )
    for k, v in kw.items():
        setattr(m, k, v)
    return m


def _add_members(repo: Repo, *members: Member) -> None:
    for m in members:
        repo.upsert_member(m, AT)


def _insert_q(
    repo: Repo,
    local_no: int,
    assignee_name: str | None,
    assignee_id: int | None = None,
    session_id: int = SESSION,
) -> int:
    return repo.insert_question(
        session_id,
        local_no,
        f"block:{local_no}",
        f"Пункт {local_no} — {assignee_name}",
        Category.TASK,
        assignee_id,
        assignee_name,
        owner_guess=assignee_name,
        at=AT,
    )


# ==== matcher: I01–I05 ====


async def test_i01_exact_match_active_only(tmp_repo: Repo):
    """I01: точное имя находит правильного ACTIVE."""
    repo = tmp_repo
    _add_members(repo, _active(1, "Влад"), _active(2, "Яся"))
    m = match_name("Влад", repo.list_active_members())
    assert m is not None and m.tg_user_id == 1 and m.display_name == "Влад"


async def test_i02_alias_from_name_variants(tmp_repo: Repo):
    """I02: подтверждённый псевдоним находится."""
    repo = tmp_repo
    _add_members(repo, _active(1, "Муш", "mush", name_variants=["Гоша"]))
    m = match_name("Гоша", repo.list_active_members())
    assert m is not None and m.tg_user_id == 1


async def test_i03_typo_levenshtein(tmp_repo: Repo):
    """I03: однозначная опечатка (lev ≤2, длина ≥4) сопоставляется."""
    repo = tmp_repo
    _add_members(repo, _active(1, "Владимир"))
    m = match_name("Владомир", repo.list_active_members())
    assert m is not None and m.tg_user_id == 1


async def test_i04_ambiguous_fuzzy_no_random_pick():
    """I04: равная близость к двум разным — None, без случайного назначения."""
    ivan = _active(1, "Иван")
    oleg = _active(2, "Олег")
    assert match_name("Ивег", [ivan, oleg]) is None


async def test_i05_archived_with_same_name_skipped(tmp_repo: Repo):
    """I05/M14: ARCHIVED с тем же именем не участвует в сопоставлении."""
    repo = tmp_repo
    _add_members(repo, _active(1, "Влад"), _active(2, "Яся"))
    repo.set_member_state(1, MembershipState.ARCHIVED, AT)
    arch = repo.get_member(1)
    m = match_name("Влад", repo.list_members())
    assert m is None, "архивный участник не должен находиться через общий список"
    # даже прямой список всех членов с state != active не даёт совпадения
    assert match_name("Влад", [arch]) is None


async def test_matcher_pending_skipped_too():
    """PENDING (защитный фильтр §28) тоже не назначается автоматически."""
    pending = Member(
        tg_user_id=3,
        display_name="Влад",
        membership_state=MembershipState.PENDING,
    )
    assert match_name("Влад", [pending]) is None


# ==== recognize: I06, I07–I10, I18 ====


async def test_i06_unknown_name_creates_single_request(tmp_repo: Repo):
    """I06/INV-11: первое имя — создан ОДИН запрос; повтор — тот же id, created=False."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(repo, _active(1, "Ян"), _active(2, "Влад"), _active(3, "Яся"))
    rid, created = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert created is True and rid is not None
    rid2, created2 = await recognize.create_request_for_name(repo, clock, SESSION, "лёха")
    assert created2 is False and rid2 == rid
    assert len(repo.list_name_requests(SESSION)) == 1


async def test_i07_i08_i09_recipients_count(tmp_repo: Repo):
    """I07–I09: выбирается min(3, доступные) РАЗНЫХ получателей."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(
        repo,
        _active(1, "Ян"),
        _active(2, "Влад"),
        _active(3, "Яся"),
        _active(4, "Марк"),
    )
    rid, created = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert created and rid is not None
    assert len(repo.list_recipients(rid)) == 3, "четыре доступных — берём трёх"
    uids = {r["user_id"] for r in repo.list_recipients(rid)}
    assert len(uids) == 3, "повторов одного получателя нет"

    # два доступных (своя БД: участники первых сценариев не мешают)
    repo2 = Repo(connect(":memory:"))
    _add_members(repo2, _active(5, "Один"), _active(6, "Два"))
    rid2, _ = await recognize.create_request_for_name(repo2, clock, SESSION + 1, "Кто")
    assert rid2 is not None
    assert len(repo2.list_recipients(rid2)) == 2

    # один доступный
    repo2.set_member_state(5, MembershipState.ARCHIVED, AT)
    rid3, _ = await recognize.create_request_for_name(repo2, clock, SESSION + 2, "Кто")
    assert rid3 is not None
    assert len(repo2.list_recipients(rid3)) == 1


async def test_i10_no_available_no_request(tmp_repo: Repo):
    """I10/§29: доступных нет — (None, False), запрос не создан."""
    repo = tmp_repo
    clock = _Clock()
    rid, created = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert rid is None and created is False
    assert repo.list_name_requests(SESSION) == []


async def test_pick_recipients_seed_reproducible(tmp_repo: Repo):
    """Один seed — один и тот же выбор; все выбранные ACTIVE с реальным id."""
    repo = tmp_repo
    _add_members(repo, *[_active(i, f"Чел{i}") for i in range(1, 9)])
    a = recognize.pick_recipients(repo, SESSION, count=3, seed=42)
    b = recognize.pick_recipients(repo, SESSION, count=3, seed=42)
    assert [m.tg_user_id for m in a] == [m.tg_user_id for m in b]
    assert len(a) == 3 and len({m.tg_user_id for m in a}) == 3
    assert all(m.membership_state is MembershipState.ACTIVE and m.tg_user_id > 0 for m in a)


async def test_pick_recipients_excludes_archived_and_synthetic(tmp_repo: Repo):
    """I26-уровень: ARCHIVED и синтетические id никогда не выбираются."""
    repo = tmp_repo
    _add_members(repo, _active(1, "Живой"))
    repo.create_pending_member("@pending", "Ожидающий", AT)  # синтетический id < 0
    arch = _active(2, "Архивный")
    _add_members(repo, arch)
    repo.set_member_state(2, MembershipState.ARCHIVED, AT)
    for seed in range(20):
        got = recognize.pick_recipients(repo, SESSION, count=3, seed=seed)
        assert [m.tg_user_id for m in got] == [1]


async def test_i18_three_blocks_one_request(tmp_repo: Repo):
    """I18/§29.5: три пункта с одним именем — один запрос, все три видны."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(repo, _active(1, "Ян"), _active(2, "Влад"), _active(3, "Яся"))
    for i in (1, 2, 3):
        _insert_q(repo, i, "Лёха")
    rid, created = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert created is True and rid is not None
    rid2, created2 = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert created2 is False and rid2 == rid
    opened = recognize.open_questions_for_name(repo, SESSION, "лёха")
    assert len(opened) == 3
    assert all(q.assignee_id is None for q in opened)


async def test_open_questions_matches_assignee_name_and_owner_guess(tmp_repo: Repo):
    """Открытые вопросы ищутся и по assignee_name, и по owner_guess; занятые — нет."""
    repo = tmp_repo
    _insert_q(repo, 1, "Лёха")  # assignee_name + owner_guess
    _insert_q(repo, 2, None)
    repo.update_question(2, owner_guess="Лёха")
    _insert_q(repo, 3, "Лёха", assignee_id=1)  # уже назначен — не открытый
    _insert_q(repo, 4, "Яся")  # другое имя
    got = recognize.open_questions_for_name(repo, SESSION, "ЛЁХА")
    assert sorted(q.id for q in got) == [1, 2]


# ==== resolve: I11–I17, I25 ====


@pytest.fixture()
async def _request_env(tmp_repo: Repo):
    """Среда с тремя участниками и открытым запросом на имя «Лёха»."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(repo, _active(1, "Ян"), _active(2, "Влад"), _active(3, "Яся"))
    qids = [_insert_q(repo, i, "Лёха") for i in (1, 2, 3)]
    rid, created = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert created and rid
    return repo, clock, rid, qids


async def test_i11_i25_first_resolve_wins_second_closed(_request_env):
    """I11/I25: первый resolved; повтор — closed, состояние БД не меняется."""
    repo, clock, rid, qids = _request_env
    res = await recognize.resolve_request(repo, clock, SESSION, rid, "known", choice_user_id=2)
    assert res["status"] == "resolved"
    assert res["member"].tg_user_id == 2
    nr = repo.get_name_request(rid)
    assert nr.state is RequestState.RESOLVED and nr.resolution_user_id == 2
    # повторный resolve того же и другого ответа — closed
    again = await recognize.resolve_request(repo, clock, SESSION, rid, "known", choice_user_id=3)
    assert again["status"] == "closed"
    nr2 = repo.get_name_request(rid)
    assert nr2.resolution_user_id == 2 and nr2.state is RequestState.RESOLVED
    # вопросы не перезаписаны вторым ответом
    for qid in qids:
        q = repo.get_question(qid)
        assert q.assignee_id == 2 and q.assignee_name == "Влад"


async def test_i12_race_exactly_one_applied(_request_env):
    """I12/INV-12: два подряд resolve — применён ровно один (второй closed)."""
    repo, clock, rid, qids = _request_env
    first = await recognize.resolve_request(repo, clock, SESSION, rid, "known", choice_user_id=1)
    second = await recognize.resolve_request(repo, clock, SESSION, rid, "known", choice_user_id=2)
    assert first["status"] == "resolved" and second["status"] == "closed"
    assert repo.get_name_request(rid).resolution_user_id == 1
    for qid in qids:
        assert repo.get_question(qid).assignee_id == 1, "второй ответ не перезаписал"
    # получатели: ответивший answered, остальные closed
    st = {r["user_id"]: r["state"] for r in repo.list_recipients(rid)}
    assert st == {1: "answered", 2: "closed", 3: "closed"}


async def test_i13_resolution_assigns_all_and_links(_request_env):
    """I13/I17: все открытые вопросы назначены (no_answer), вариант имени
    сохранён, вопросы связаны с запросом."""
    repo, clock, rid, qids = _request_env
    res = await recognize.resolve_request(repo, clock, SESSION, rid, "known", choice_user_id=3)
    assert res["status"] == "resolved"
    questions = res["questions"]
    assert sorted(q.id for q in questions) == sorted(qids)
    for qid in qids:
        q = repo.get_question(qid)
        assert q.assignee_id == 3
        assert q.assignee_name == "Яся"
        assert q.status is Status.NO_ANSWER
        assert q.name_request_id == rid
    # связь через list_questions_by_request
    assert sorted(q.id for q in repo.list_questions_by_request(rid)) == sorted(qids)
    # name_variants: raw_name сохранён (I17)
    member = repo.get_member(3)
    assert "Лёха" in member.name_variants
    # получатели обновлены
    st = {r["user_id"]: r["state"] for r in repo.list_recipients(rid)}
    assert st[3] == "answered"


async def test_i14_unknown_closes_without_assignment(_request_env):
    """I14/§29.2: «Не знаю» — запрос закрыт, имя неразрешённо, resolution None."""
    repo, clock, rid, qids = _request_env
    res = await recognize.resolve_request(repo, clock, SESSION, rid, "unknown", answer_user_id=1)
    assert res["status"] == "unknown"
    nr = repo.get_name_request(rid)
    assert nr.state is RequestState.RESOLVED and nr.resolution_user_id is None
    for qid in qids:
        q = repo.get_question(qid)
        assert q.assignee_id is None, "«не знаю» не назначает вопросов"
    # имя можно спросить в следующей сессии — здесь проверяем только закрытие
    st = {r["user_id"]: r["state"] for r in repo.list_recipients(rid)}
    assert st == {1: "closed", 2: "closed", 3: "closed"}


async def test_i15_nobody_waits_username(_request_env):
    """I15/§29.3: «Никого из списка» — state=USERNAME, ожидание ввода."""
    repo, clock, rid, _ = _request_env
    res = await recognize.resolve_request(repo, clock, SESSION, rid, "nobody", answer_user_id=2)
    assert res["status"] == "wait_username"
    nr = repo.get_name_request(rid)
    assert nr.state is RequestState.USERNAME
    assert nr.resolution_user_id == 2
    # после nobody «known» уже не работает (запрос закрыт для других исходов)
    late = await recognize.resolve_request(repo, clock, SESSION, rid, "known", choice_user_id=3)
    assert late["status"] == "closed"


async def test_i16_username_saved_no_member_created(_request_env):
    """I16/§29.3: username сохранён как ожидающий, участники НЕ созданы."""
    repo, clock, rid, _ = _request_env
    res = await recognize.resolve_request(repo, clock, SESSION, rid, "nobody", answer_user_id=1)
    assert res["status"] == "wait_username"
    res = await recognize.resolve_request(
        repo, clock, SESSION, rid, "username", username_input="@new_guy"
    )
    assert res["status"] == "username_saved"
    row = repo.find_pending_username("new_guy")
    assert row is not None
    assert row["norm_username"] == "new_guy"
    assert row["request_id"] == rid
    assert row["session_id"] == SESSION
    assert row["raw_name"] == "Лёха"
    # участников не прибавилось: 3, все ACTIVE с реальными id
    members = repo.list_members()
    assert len(members) == 3
    assert all(m.tg_user_id > 0 for m in members)
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) FROM members WHERE membership_state='pending'"
        ).fetchone()[0]
        == 0
    )


async def test_i16b_bad_username_rejected(_request_env):
    """Некорректный username → bad_username, ничего не сохранено."""
    repo, clock, rid, _ = _request_env
    await recognize.resolve_request(repo, clock, SESSION, rid, "nobody", answer_user_id=1)
    res = await recognize.resolve_request(
        repo, clock, SESSION, rid, "username", username_input="1некорректный!"
    )
    assert res["status"] == "bad_username"
    assert repo.list_pending_usernames(SESSION) == []
    # запрос остался в USERNAME — можно ввести заново
    res2 = await recognize.resolve_request(
        repo, clock, SESSION, rid, "username", username_input="good_name"
    )
    assert res2["status"] == "username_saved"


async def test_i16c_username_only_in_username_state(tmp_repo: Repo):
    """username принимается только в state=USERNAME; иначе closed."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(repo, _active(1, "Ян"), _active(2, "Влад"))
    qid = _insert_q(repo, 1, "Лёха")
    rid, _ = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert qid and rid
    res = await recognize.resolve_request(
        repo, clock, SESSION, rid, "username", username_input="good_name"
    )
    assert res["status"] == "closed"
    assert repo.list_pending_usernames(SESSION) == []


async def test_resolve_unknown_request_id(tmp_repo: Repo):
    """Несуществующий/чужой request_id → unknown_request, без исключений."""
    repo = tmp_repo
    clock = _Clock()
    res = await recognize.resolve_request(repo, clock, SESSION, 999, "known", choice_user_id=1)
    assert res["status"] == "unknown_request"


async def test_resolve_known_requires_active_member(tmp_repo: Repo):
    """Выбор PENDING/ARCHIVED участника не назначает: closed, данные не меняются."""
    repo = tmp_repo
    clock = _Clock()
    arch = _active(2, "Влад")
    _add_members(repo, _active(1, "Ян"), arch)
    repo.set_member_state(2, MembershipState.ARCHIVED, AT)
    qid = _insert_q(repo, 1, "Лёха")
    rid, _ = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert qid and rid
    res = await recognize.resolve_request(repo, clock, SESSION, rid, "known", choice_user_id=2)
    assert res["status"] == "closed", "архивный не может быть выбран (§29, INV-08)"
    nr = repo.get_name_request(rid)
    assert nr.state is RequestState.OPEN, "запрос остался открытым"
    assert repo.get_question(qid).assignee_id is None


# ==== expire: §29.6 / I24-уровень ====


async def test_expire_requests_open_expired_resolved_untouched(_request_env):
    """§29.6: open→expired, waiting→closed; resolved/username не тронуты."""
    repo, clock, rid, _ = _request_env
    # второй запрос: resolved
    _add_members(repo, _active(4, "Марк"))
    rid2, _ = await recognize.create_request_for_name(repo, clock, SESSION, "Кто-то")
    assert rid2
    await recognize.resolve_request(repo, clock, SESSION, rid2, "unknown", answer_user_id=1)
    # третий: USERNAME
    rid3, _ = await recognize.create_request_for_name(repo, clock, SESSION, "Ещё кто-то")
    assert rid3
    await recognize.resolve_request(repo, clock, SESSION, rid3, "nobody", answer_user_id=1)

    n = await recognize.expire_requests(repo, clock, SESSION)
    assert n == 1, "только исходный rid был open"
    assert repo.get_name_request(rid).state is RequestState.EXPIRED
    assert repo.get_name_request(rid2).state is RequestState.RESOLVED
    assert repo.get_name_request(rid3).state is RequestState.USERNAME
    st = {r["user_id"]: r["state"] for r in repo.list_recipients(rid)}
    assert set(st.values()) == {"closed"}
    # очередь опустела
    assert repo.list_open_requests_for(1) == []


async def test_expire_requests_twice_idempotent(_request_env):
    """Повторный вызов expire ничего не меняет (возвращает 0)."""
    repo, clock, rid, _ = _request_env
    assert await recognize.expire_requests(repo, clock, SESSION) == 1
    assert await recognize.expire_requests(repo, clock, SESSION) == 0


# ==== roster: M-уровень (UI-15/26, архив 27) ====


async def test_roster_add_bad_format(tmp_repo: Repo):
    """UI-15: неверный формат → (None, 'bad_format'), ничего не создано."""
    repo = tmp_repo
    clock = _Clock()
    for bad in ("", "abc", "1abcd", "has space", "очень_длинное_имя_превышающее_лимит_длины!!"):
        m, code = await roster.add_member_by_username(repo, _Settings(), clock, bad)
        assert m is None and code == "bad_format", bad
    assert repo.list_members() == []


@pytest.mark.parametrize(
    "raw,expected_norm",
    [("@Vasya", "vasya"), ("vasya", "vasya"), ("VAS YA", None), ("@A" * 20, None)],
)
async def test_roster_add_format_variants(raw, expected_norm, tmp_repo: Repo):
    """Формат принимается/отклоняется по USERNAME_RE (документированный эталон)."""
    repo = tmp_repo
    clock = _Clock()
    m, code = await roster.add_member_by_username(repo, _Settings(), clock, raw)
    if expected_norm is None:
        assert code == "bad_format" and m is None
    else:
        assert code == "created" and m is not None and m.username == expected_norm


async def test_roster_add_created_pending_and_no_duplicate(tmp_repo: Repo):
    """Создана PENDING-запись; повторное добавление — не дубль (M21)."""
    repo = tmp_repo
    clock = _Clock()
    m1, code1 = await roster.add_member_by_username(repo, _Settings(), clock, "@Vasya")
    assert code1 == "created"
    assert m1 is not None
    assert m1.membership_state is MembershipState.PENDING
    assert m1.tg_user_id < 0, "синтетический id"
    m2, code2 = await roster.add_member_by_username(repo, _Settings(), clock, "vasya")
    assert code2 == "exists"
    assert m2.tg_user_id == m1.tg_user_id
    assert repo.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1


async def test_roster_add_existing_active_by_username(tmp_repo: Repo):
    """Добавление username уже существующего ACTIVE → exists, без дубля (M05/M21)."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(repo, _active(501, "Вася", "vasya"))
    m, code = await roster.add_member_by_username(repo, _Settings(), clock, "@Vasya")
    assert code == "exists"
    assert m is not None and m.tg_user_id == 501
    assert m.membership_state is MembershipState.ACTIVE
    assert repo.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1


async def test_roster_add_existing_archived_by_username(tmp_repo: Repo):
    """username архивного участника с реальным id → exists (не дублировать)."""
    repo = tmp_repo
    clock = _Clock()
    arch = _active(502, "Старожил", "oldie")
    _add_members(repo, arch)
    repo.set_member_state(502, MembershipState.ARCHIVED, AT)
    m, code = await roster.add_member_by_username(repo, _Settings(), clock, "@oldie")
    assert code == "exists"
    assert m is not None and m.tg_user_id == 502
    assert m.membership_state is MembershipState.ARCHIVED, "состояние не меняется"


async def test_roster_archive_and_restore(tmp_repo: Repo):
    """§27: архивирование и восстановление переключают state; защита id."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(repo, _active(501, "Вася", "vasya"))
    assert await roster.archive_member(repo, clock, 501) is True
    assert repo.get_member(501).membership_state is MembershipState.ARCHIVED
    # повторное архивирование — False (нет перехода)
    assert await roster.archive_member(repo, clock, 501) is False
    # восстановление
    assert await roster.restore_member(repo, clock, 501) is True
    assert repo.get_member(501).membership_state is MembershipState.ACTIVE
    assert await roster.restore_member(repo, clock, 501) is False
    # защитные проверки: синтетический/несуществующий
    assert await roster.archive_member(repo, clock, -1) is False
    assert await roster.restore_member(repo, clock, -3) is False
    assert await roster.archive_member(repo, clock, 9999) is False
    assert await roster.restore_member(repo, clock, 9999) is False
    # история не удалена (§27): имя и варианты сохраняются в архиве
    repo.add_name_variant(501, "Васечка")
    variants_before = repo.get_member(501).name_variants
    assert await roster.archive_member(repo, clock, 501) is True
    after = repo.get_member(501)
    assert after.name_variants == variants_before
    assert after.display_name == "Вася"
    assert after.username == "vasya"


async def test_roster_admin_list_sorted_by_username(tmp_repo: Repo):
    """UI-13: ACTIVE по username (нормализованно), None в конец; архив отдельно."""
    repo = tmp_repo
    _add_members(
        repo,
        _active(1, "Ян", "yan"),
        _active(2, "Влад", "Vlad"),
        _active(3, "Без ника", None),
    )
    active = roster.list_for_admin(repo)
    # username хранится НОРМАЛИЗОВАННЫМ (ТЗ B1/B5, единый нормализатор),
    # сортировка по lower(username), None в конец.
    assert [m.username for m in active] == ["vlad", "yan", None], (
        "сортировка по lower(username), None в конец"
    )
    repo.set_member_state(1, MembershipState.ARCHIVED, AT)
    assert [m.tg_user_id for m in roster.list_for_admin(repo)] == [2, 3]
    archived = roster.list_archived(repo)
    assert [m.tg_user_id for m in archived] == [1]
    assert roster.list_archived(repo)[0].username == "yan"


async def test_roster_list_excludes_pending_and_empty_archive(tmp_repo: Repo):
    """PENDING не в админ-списке; пустой архив — пустой список (M22-уровень)."""
    repo = tmp_repo
    clock = _Clock()
    await roster.add_member_by_username(repo, _Settings(), clock, "@newman")
    assert roster.list_for_admin(repo) == []
    assert roster.list_archived(repo) == []


# ==== registration: закрытый список (§26, INV-09) ====


def _tg_user(uid: int, username: str | None = None, first: str = "Имя") -> dict:
    d: dict = {"id": uid, "first_name": first, "is_bot": False}
    if username:
        d["username"] = username
    return d


async def test_registration_stranger_pending_when_approval_required(tmp_repo: Repo):
    """M01/INV-09: посторонний /start при require_admin_approval=True → PENDING."""
    repo = tmp_repo
    api = FakeApi()
    res = await registration.ensure_member(
        repo, api, _Settings(require_admin_approval=True), _tg_user(9001, "stranger"), AT
    )
    assert res.membership_state is MembershipState.PENDING
    assert res.activated is False
    assert repo.get_member(9001).membership_state is MembershipState.PENDING


async def test_registration_stranger_active_without_approval(tmp_repo: Repo):
    """Прежнее поведение при require_admin_approval=False: посторонний → ACTIVE."""
    repo = tmp_repo
    api = FakeApi()
    res = await registration.ensure_member(
        repo, api, _Settings(require_admin_approval=False), _tg_user(9002, "friend"), AT
    )
    assert res.membership_state is MembershipState.ACTIVE
    assert res.activated is True


async def test_registration_pending_bound_by_username(tmp_repo: Repo):
    """M03/§26: добавленный админом (PENDING, синтетический id, username X)
    при /start с username X → привязка к реальному id, ACTIVE, синтетической
    записи больше нет."""
    repo = tmp_repo
    clock = _Clock()
    pending, code = await roster.add_member_by_username(repo, _Settings(), clock, "@newcomer")
    assert code == "created" and pending.tg_user_id < 0
    synth_id = pending.tg_user_id

    api = FakeApi()
    res = await registration.ensure_member(
        repo, api, _Settings(), _tg_user(7001, "NewComer", first="Новый"), AT
    )
    assert res.activated is True
    m = repo.get_member(7001)
    assert m is not None
    assert m.membership_state is MembershipState.ACTIVE
    assert m.username == "newcomer"
    assert repo.get_member(synth_id) is None, "синтетическая запись исчезла после привязки"
    assert repo.get_member_by_username("newcomer").tg_user_id == 7001


async def test_registration_pending_bound_ignores_approval_flag(tmp_repo: Repo):
    """Привязка по username работает и при require_admin_approval=True (это
    НЕ посторонний: username совпадает с предварительной записью)."""
    repo = tmp_repo
    clock = _Clock()
    await roster.add_member_by_username(repo, _Settings(), clock, "@invited")
    res = await registration.ensure_member(
        repo,
        FakeApi(),
        _Settings(require_admin_approval=True),
        _tg_user(7002, "invited"),
        AT,
    )
    assert res.activated is True
    assert repo.get_member(7002).membership_state is MembershipState.ACTIVE


async def test_registration_existing_user_by_id_stays(tmp_repo: Repo):
    """M05/M06/INV-10: запись с tg_user_id главнее username; PENDING→ACTIVE."""
    repo = tmp_repo
    api = FakeApi()
    # существующий ACTIVE сменил username — id прежний, state не тронут
    first = await registration.ensure_member(
        repo, api, _Settings(), _tg_user(8001, "old_nick", first="Вася"), AT
    )
    assert first.activated is True
    second = await registration.ensure_member(
        repo, api, _Settings(), _tg_user(8001, "new_nick", first="Вася"), AT
    )
    assert second.activated is False, "уже был ACTIVE — перехода не было"
    m = repo.get_member(8001)
    assert m.username == "new_nick"
    assert m.membership_state is MembershipState.ACTIVE
    assert repo.get_member_by_username("old_nick") is None, "username обновился"

    # PENDING по id (добавлен админом напрямую) → /start активирует
    repo.set_member_state(8001, MembershipState.PENDING, AT)
    third = await registration.ensure_member(repo, api, _Settings(), _tg_user(8001, "new_nick"), AT)
    assert third.activated is True
    assert repo.get_member(8001).membership_state is MembershipState.ACTIVE


async def test_registration_username_taken_by_other_real_user(tmp_repo: Repo):
    """M07/§8.2: username существующей записи с РЕАЛЬНЫМ id не переносит её
    другому Telegram ID: новый пользователь с тем же username не получает
    чужую запись."""
    repo = tmp_repo
    api = FakeApi()
    await registration.ensure_member(
        repo, api, _Settings(), _tg_user(6001, "nick", first="Старый"), AT
    )
    # другой человек занял username "nick" и нажал /start
    await registration.ensure_member(
        repo,
        api,
        _Settings(require_admin_approval=True),
        _tg_user(6002, "nick", first="Новый"),
        AT,
    )
    old = repo.get_member(6001)
    assert old is not None and old.username == "nick"
    assert old.display_name == "Старый", "чужая запись не перезаписана"
    assert repo.get_member(6002) is not None, "новый пользователь получил свою запись"
    assert repo.get_member(6002).tg_user_id == 6002
    # 6001 остался ACTIVE, свои варианты имён сохранил
    assert old.membership_state is MembershipState.ACTIVE
    assert "Старый" in old.name_variants


async def test_registration_pending_bound_by_username_match(tmp_repo: Repo):
    """§26 (буквально): PENDING-запись по username привязывается к тому, кто
    пришёл с этим username, — Telegram-username уникален, другой проверки
    идентичности нет. Синтетическая запись исчезает."""
    repo = tmp_repo
    clock = _Clock()
    pending, _ = await roster.add_member_by_username(repo, _Settings(), clock, "@taken")
    synth_id = pending.tg_user_id
    res = await registration.ensure_member(
        repo,
        FakeApi(),
        _Settings(require_admin_approval=True),
        _tg_user(7100, "taken", first="Захватчик"),
        AT,
    )
    m = repo.get_member(7100)
    assert res.activated is True
    assert m.membership_state is MembershipState.ACTIVE
    assert m.username == "taken"
    assert repo.get_member(synth_id) is None
    assert repo.get_member_by_username("taken").tg_user_id == 7100


async def test_registration_upsert_preserves_can_dm(tmp_repo: Repo):
    """can_dm не сбрасывается повторным /start (сохранение прежнего поведения)."""
    repo = tmp_repo
    api = FakeApi()
    await registration.ensure_member(repo, api, _Settings(), _tg_user(8100, "dmer"), AT)
    repo.set_member_dm_ok(8100, True)
    res = await registration.ensure_member(repo, api, _Settings(), _tg_user(8100, "dmer"), AT)
    assert res.can_dm is True


async def test_member_display_format():
    """member_display: @username для отображения (§8.2)."""
    assert registration.member_display("vasya") == "@vasya"
    assert registration.member_display("@vasya") == "@vasya"
    assert registration.member_display(None) == ""


# ==== NameRequest roundtrip (защита контракта для пакета C) ====


async def test_name_request_dataclass_roundtrip(tmp_repo: Repo):
    """NameRequest из Repo несёт norm/raw/state/resolution_user_id."""
    repo = tmp_repo
    clock = _Clock()
    _add_members(repo, _active(1, "Ян"))
    rid, _ = await recognize.create_request_for_name(repo, clock, SESSION, "Лёха")
    assert rid
    nr: NameRequest = repo.get_name_request(rid)
    assert nr.norm_name == "леха"
    assert nr.raw_name == "Лёха"
    assert nr.state is RequestState.OPEN
    assert nr.resolution_user_id is None
    assert nr.created_at is not None


# ==== рандом без seed не падает и даёт валидный набор ====


async def test_pick_recipients_no_seed_valid(tmp_repo: Repo):
    repo = tmp_repo
    _add_members(repo, *[_active(i, f"Ч{i}") for i in range(1, 6)])
    got = recognize.pick_recipients(repo, SESSION, count=3)
    assert len(got) == 3
    assert len({m.tg_user_id for m in got}) == 3


async def test_roster_username_re_documents_boundary():
    """USERNAME_RE: 4–32 символа, буквы/цифры/подчёркивание, не начинается
    с цифры (документированный эталон; Telegram фактически 5–32, допускаем 4)."""
    assert roster.USERNAME_RE.match("abcd")
    assert roster.USERNAME_RE.match("a" * 32)
    assert roster.USERNAME_RE.match("user_name1")
    assert not roster.USERNAME_RE.match("abc")  # < 4
    assert not roster.USERNAME_RE.match("a" * 33)  # > 32
    assert not roster.USERNAME_RE.match("1abc")  # цифра первой
    assert not roster.USERNAME_RE.match("ab-cd")  # дефис
    assert not roster.USERNAME_RE.match("")  # пусто
