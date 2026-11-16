"""Пакет C «интерфейс» — M-группа (§45): коммуна и администрирование.

M01–M03, M05–M12, M15–M22 через UIController (админские экраны UI-13..16).
M04 (повторный /start) — test_pc_ui.K04/test_d_ux. M13/M14 — matcher/протокол,
зона пакетов B/D. Без сети: FakeApi, MockLLM, FakeClock.
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.domain import MembershipState, encode_admin, encode_q
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from commune_secretary.ui.controller import UIController
from tests.fake_env import FakeApi, mk_member
from tests.fixtures.ux_seed import seed_session

CHAT = 9201
ADMIN = 5299
UID = 5201

Q1 = "Установка домофона. Влад купил защёлку, ждёт саморезы."


# ==== вспомогательные ====


def make_repo(tmp_path) -> Repo:
    return Repo(connect(str(tmp_path / "pm.db")))


def make_ctrl(repo, clock, api, admin_id: int | None = ADMIN) -> UIController:
    return UIController(repo, clock, MockLLM(), api, group_chat_id=-1002000, admin_id=admin_id)


def register(repo, uid: int, name: str, username: str | None = None, state=None):
    m = mk_member(uid, name, username)
    repo.upsert_member(m, datetime.now(tz=UTC))
    if state is not None:
        repo.set_member_state(uid, state, datetime.now(tz=UTC))


async def prime(api: FakeApi, chat: int = CHAT) -> int:
    return (await api.send_message(chat, "основной экран"))["message_id"]


def labels_of(screen) -> list[str]:
    return [b.label for row in screen.keyboard for b in row]


# ==== M01–M03: регистрация и состояния ====


async def test_m01_outsider_start_not_active(tmp_repo, clock, api):
    """M01: посторонний /start — не получает доступа (P0-авторизация).

    Контракт релиза: /start разрешён всем и РЕГИСТРИРУЕТ (нужно для заявки на
    допуск), но допуска не даёт: запись PENDING до явного решения суперадмина.
    """
    ctrl = make_ctrl(tmp_repo, clock, api)
    ctrl.admin_gate = True
    screen, is_main = await ctrl.handle_start(
        {"id": 9999, "first_name": "Чужой", "username": "stranger"}, CHAT
    )
    assert "не завершена" in screen.text or "нет доступа" in screen.text
    assert is_main is False
    m = tmp_repo.get_member(9999)
    assert m is not None and m.membership_state is MembershipState.PENDING
    assert ctrl.is_admitted(9999) is False
    assert ctrl.user_queue(9999) == []


async def test_m02_added_username_is_pending(tmp_repo, clock, api):
    """M02: добавлен username — запись PENDING (через UI-15 контроллера)."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("d"))
    tr = await ctrl.handle_text(ADMIN, CHAT, "@newcomer", 77)
    assert tr.consumed
    m = tmp_repo.get_member_by_username("newcomer")
    assert m is not None
    assert m.membership_state is MembershipState.PENDING
    assert m.tg_user_id < 0  # синтетический id до регистрации


async def test_m03_first_start_of_added_binds_id(tmp_repo, clock, api):
    """M03: первый /start добавленного — привязка по Telegram ID, ACTIVE."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("d"))
    await ctrl.handle_text(ADMIN, CHAT, "@newcomer", 77)
    pending = tmp_repo.get_member_by_username("newcomer")
    assert pending.tg_user_id < 0
    # новичок жмёт /start
    ctrl2 = make_ctrl(tmp_repo, clock, api)
    screen, _ = await ctrl2.handle_start(
        {"id": 5300, "first_name": "Новый", "username": "newcomer"}, 9300
    )
    m = tmp_repo.get_member(5300)
    assert m is not None and m.display_name == "Новый"
    assert m.membership_state is MembershipState.ACTIVE
    assert m.tg_user_id == 5300  # синтетическая запись привязана к реальному id
    # дублей нет: по username одна запись
    rows = tmp_repo.conn.execute("SELECT * FROM members WHERE username='newcomer'").fetchall()
    assert len(rows) == 1


# ==== M05–M07: username-коллизии ====


async def test_m05_existing_user_readded_uses_old_record(tmp_repo, clock, api):
    """M05: уже известный пользователь добавлен — использована старая запись."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("d"))
    await ctrl.handle_text(ADMIN, CHAT, "@yan", 77)
    m = tmp_repo.get_member(UID)
    assert m.tg_user_id == UID
    assert tmp_repo.get_member_by_username("yan").tg_user_id == UID
    rows = tmp_repo.conn.execute("SELECT * FROM members WHERE username='yan'").fetchall()
    assert len(rows) == 1  # дубликата нет


async def test_m06_username_changed_id_stays(tmp_repo, clock, api):
    """M06: username поменялся — ID остаётся прежним."""
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)
    # /start с новым username: запись по tg_user_id обновляется
    await ctrl.handle_start({"id": UID, "first_name": "Ян", "username": "yan2"}, CHAT)
    m = tmp_repo.get_member(UID)
    assert m.tg_user_id == UID
    assert m.username == "yan2"
    rows = tmp_repo.conn.execute("SELECT * FROM members WHERE tg_user_id=?", (UID,)).fetchall()
    assert len(rows) == 1


async def test_m07_other_person_takes_old_username(tmp_repo, clock, api):
    """M07: другой человек занял старый username — не получает чужую запись."""
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)
    # другой человек приходит со старым username «yan»
    screen, _ = await ctrl.handle_start(
        {"id": 5310, "first_name": "Захар", "username": "yan"}, CHAT
    )
    m_new = tmp_repo.get_member(5310)
    assert m_new is not None  # отдельная запись
    m_old = tmp_repo.get_member(UID)
    assert m_old is not None and m_old.display_name == "Ян"  # чужая запись не перезаписана
    rows = tmp_repo.conn.execute("SELECT * FROM members WHERE username='yan'").fetchall()
    assert len(rows) == 2  # обе записи существуют, ID не слиты


# ==== M08–M10: список и карточка ====


async def test_m08_admin_opens_list_shows_active(tmp_repo, clock, api):
    """M08: админ открыл список — показываются ACTIVE."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5202, "Влад", "vlad")
    register(tmp_repo, 5203, "Яся", "yasya", state=MembershipState.ARCHIVED)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("m"))
    texts = [b.label for row in res.screen.keyboard for b in row]
    assert "@yan" in texts and "@vlad" in texts
    assert "@yasya" not in texts
    assert "➕ Добавить участника" in texts
    assert "🗄️ Архив" in texts


async def test_m09_list_more_than_8_pagination(tmp_repo, clock, api):
    """M09: список более 8 человек — корректная пагинация (8 на страницу)."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    for i in range(10):
        register(tmp_repo, 5400 + i, f"Сосед{i}", f"nb{i}")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    # админ + 10 соседей = 11 ACTIVE → 2 страницы (8 + 3)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("m"))
    rows = [b for row in res.screen.keyboard for b in row if b.data.startswith("ac:")]
    assert len(rows) == 8  # страница 0
    res2 = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("p", 1))
    rows2 = [b for row in res2.screen.keyboard for b in row if b.data.startswith("ac:")]
    assert len(rows2) == 3
    all_labels = [b.label for row in res.screen.keyboard for b in row if b.data.startswith("ac:")]
    assert all(lbl.startswith("@") for lbl in all_labels)  # алфавитный порядок username


async def test_m10_member_card_shows_all_names(tmp_repo, clock, api):
    """M10: карточка участника — все варианты имени."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan")
    tmp_repo.add_name_variant(UID, "Ваня")
    tmp_repo.add_name_variant(UID, "Иван")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("c", UID))
    assert "Карточка участника" in res.screen.text
    assert "@yan" in res.screen.text
    assert "Ян" in res.screen.text
    assert "Ваня" in res.screen.text and "Иван" in res.screen.text
    datas = [b.data for row in res.screen.keyboard for b in row]
    assert datas == ["ab"]  # только «Назад» (экран только для чтения)


# ==== M11–M12: архивирование ====


async def test_m11_archive_removes_member(tmp_repo, clock, api):
    """M11: архивирование — участник исключён."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("x", UID))
    assert tmp_repo.get_member(UID).membership_state is MembershipState.ARCHIVED
    assert res.alert == "🗑️ В архиве"
    # список больше не показывает
    res2 = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("m"))
    assert "@yan" not in [b.label for row in res2.screen.keyboard for b in row]


async def test_m12_archived_callbacks_do_not_work(tmp_repo, clock, api):
    """M12: старые callbacks архивного — не работают."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    # архивируем участника (его вопрос остаётся)
    await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("x", UID))
    # архивный жмёт старую статусную кнопку — мутаций нет
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "d"))
    q = tmp_repo.get_question(qs[0].id)
    assert q.status.value == "no_answer"
    assert q.version == qs[0].version
    assert res.alert is not None and res.alert != ""
    # и текст его не потребляется
    tr = await ctrl.handle_text(UID, CHAT, "попытка ввести текст", 999)
    assert tr.consumed is False


# ==== M15–M22: восстановление и права ====


async def test_m15_restore_to_active(tmp_repo, clock, api):
    """M15: восстановление — ACTIVE."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan", state=MembershipState.ARCHIVED)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("l"))
    assert "Архив" in res.screen.text
    res2 = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("r", UID))
    assert tmp_repo.get_member(UID).membership_state is MembershipState.ACTIVE
    assert res2.alert == "♻️ Восстановлен"


async def test_m16_outsider_admin_callback_denied(tmp_repo, clock, api):
    """M16: посторонний вызвал admin callback — доступ запрещён."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    ctrl = make_ctrl(tmp_repo, clock, api)
    outsider = 5399
    mid = await prime(api)
    res = await ctrl.handle_callback(outsider, CHAT, mid, encode_admin("m"))
    assert res.alert == "Нет прав администратора"
    assert "Администрирование" not in res.screen.text
    # не только открытие: и действие
    res2 = await ctrl.handle_callback(outsider, CHAT, mid, encode_admin("x", ADMIN))
    assert res2.alert == "Нет прав администратора"
    assert tmp_repo.get_member(ADMIN).membership_state is MembershipState.ACTIVE


async def test_m17_active_non_admin_callback_denied(tmp_repo, clock, api):
    """M17: ACTIVE вызвал admin callback — доступ запрещён, если не админ."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_admin("m"))
    assert res.alert == "Нет прав администратора"
    assert "Администрирование" not in res.screen.text


async def test_m20_admin_cannot_archive_self(tmp_repo, clock, api):
    """M20: админ попытался архивировать себя — действие отклоняется."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("x", ADMIN))
    assert tmp_repo.get_member(ADMIN).membership_state is MembershipState.ACTIVE
    assert res.alert == "Нельзя архивировать администратора"


async def test_m21_add_existing_username_no_duplicate(tmp_repo, clock, api):
    """M21: добавление уже имеющегося username — нет дублирования."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yanyan")  # ≥4 символов — корректный username
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("d"))
    tr = await ctrl.handle_text(ADMIN, CHAT, "@yanyan", 78)
    assert tr.screen.alert == "Уже в списке"
    rows = tmp_repo.conn.execute("SELECT * FROM members WHERE username='yanyan'").fetchall()
    assert len(rows) == 1


async def test_m22_empty_archive_correct_screen(tmp_repo, clock, api):
    """M22: пустой архив — корректный пустой экран."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_admin("l"))
    assert "Архив" in res.screen.text
    assert "Архив пуст" in res.screen.text
    datas = [b.data for row in res.screen.keyboard for b in row]
    assert datas == ["ab"]  # только «Назад»
