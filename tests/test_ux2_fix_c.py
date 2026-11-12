"""Пакет C (UX-fix): «Моё имя» и «Администрирование» перенесены с главной
в экран «Как это работает». Только перестановка кнопок, без новых функций.

C01 главная — ровно две кнопки в заданном порядке; C02/C03 состав help-клавиатуры
по правам; C04 «Моё имя» открывается и возвращается (в т.ч. из help);
C05 admin-callback постороннего отклоняется без мутаций; C06 навигация
по этим экранам не создаёт новых сообщений (только editMessageText).
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.llm.mock import MockLLM
from commune_secretary.ui import screens as scr
from commune_secretary.ui.controller import UIController
from tests.fake_env import FakeApi, mk_member

CHAT = 9301
UID = 5301
ADMIN = 5399


# ==== локальные мини-хелперы (по образцу tests/test_pc_ui.py) ====


def make_ctrl(repo, clock, api, admin_id: int | None = None) -> UIController:
    return UIController(repo, clock, MockLLM(), api, group_chat_id=-1002000, admin_id=admin_id)


def register(repo, uid: int, name: str, username: str | None = None):
    repo.upsert_member(mk_member(uid, name, username), datetime.now(tz=UTC))


async def prime(api: FakeApi, chat: int = CHAT) -> int:
    return (await api.send_message(chat, "основной экран"))["message_id"]


def labels_of(screen) -> list[str]:
    return [b.label for row in screen.keyboard for b in row]


def datas_of(screen) -> list[str]:
    return [b.data for row in screen.keyboard for b in row]


# ==== C01: на главной строго две кнопки ====


async def test_c01_main_has_exactly_two_buttons(tmp_repo, clock, api):
    """C01: главная — «📋 Мои вопросы», затем «ℹ️ Как это работает»; и для админа так же."""
    register(tmp_repo, UID, "Ян", "yan")
    # чистая функция: is_admin больше не влияет на клавиатуру
    s = scr.main_screen("", {"total": 0}, True, is_admin=True)
    assert labels_of(s) == ["📋 Мои вопросы", "ℹ️ Как это работает"]
    # живой переход через контроллер
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, "mn")
    assert labels_of(res.screen) == ["📋 Мои вопросы", "ℹ️ Как это работает"]


# ==== C02/C03: «Администрирование» теперь внутри «Как это работает» ====


async def test_c02_help_non_admin_no_admin_button(tmp_repo, clock, api):
    """C02: у обычного участника в help нет «am», есть «nme» и «mn»."""
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)  # admin_id не задан
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, "hp")
    ds = datas_of(res.screen)
    assert "am" not in ds
    assert "nme" in ds and "mn" in ds


async def test_c03_help_admin_has_admin_button_between(tmp_repo, clock, api):
    """C03: у администратора в help есть «am»: после «nme», до «mn»."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    ctrl = make_ctrl(tmp_repo, clock, api, admin_id=ADMIN)
    mid = await prime(api)
    res = await ctrl.handle_callback(ADMIN, CHAT, mid, "hp")
    ds = datas_of(res.screen)
    assert ds == ["nme", "am", "mn"]


# ==== C04: «Моё имя» открывается и возвращается без ошибок ====


async def test_c04_name_screen_opens_from_help_and_back(tmp_repo, clock, api):
    """C04: nme -> экран с «Основное имя», mn -> главная; из help тоже работает."""
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, "mn")
    # из help: nme доступен
    res_hp = await ctrl.handle_callback(UID, CHAT, mid, "hp")
    assert "nme" in datas_of(res_hp.screen)
    res_nme = await ctrl.handle_callback(UID, CHAT, mid, "nme")
    assert "Основное имя" in res_nme.screen.text
    res_mn = await ctrl.handle_callback(UID, CHAT, mid, "mn")
    assert "Секретарь коммуны" in res_mn.screen.text
    # и напрямую (навигация без мутаций продолжает работать)
    res_nme2 = await ctrl.handle_callback(UID, CHAT, mid, "nme")
    assert "Основное имя" in res_nme2.screen.text
    res_mn2 = await ctrl.handle_callback(UID, CHAT, mid, "mn")
    assert "Секретарь коммуны" in res_mn2.screen.text


# ==== C05: административные callbacks недоступны посторонним ====


async def test_c05_admin_callback_denied_for_regular_member(tmp_repo, clock, api):
    """C05: обычный участник жмёт «am» — alert «Нет прав администратора», главная, без мутаций."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api, admin_id=ADMIN)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, "mn")
    before = tmp_repo.get_ui_state(UID)
    members_before = [(m.tg_user_id, m.membership_state) for m in tmp_repo.list_members()]

    res = await ctrl.handle_callback(UID, CHAT, mid, "am")

    assert res.alert == "Нет прав администратора"
    assert "Секретарь коммуны" in res.screen.text  # главная, не админка
    after = tmp_repo.get_ui_state(UID)
    assert after["message_id"] == before["message_id"]
    assert after["screen"] == {"s": "main"}
    members_after = [(m.tg_user_id, m.membership_state) for m in tmp_repo.list_members()]
    assert members_after == members_before


# ==== C06: навигация по этим экранам не создаёт новых сообщений ====


async def test_c06_navigation_edits_single_message(tmp_repo, clock, api):
    """C06: mn -> hp -> nme -> hp -> mn по одному message_id: sendMessage только priming."""
    register(tmp_repo, UID, "Ян", "yan")
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    assert len(api.messages(CHAT, "sendMessage")) == 1

    for data in ("mn", "hp", "nme", "hp", "mn"):
        res = await ctrl.handle_callback(UID, CHAT, mid, data)
        assert res.screen is not None

    assert len(api.messages(CHAT, "sendMessage")) == 1, "новых сообщений нет"
    assert len(api.messages(CHAT, "editMessageText")) == 5, "переходы идут через edit"
    st = tmp_repo.get_ui_state(UID)
    assert st["message_id"] == mid, "актуальное сообщение не сменилось"
    assert api.screen_markup(CHAT, mid).get("inline_keyboard"), "клавиатура на месте"
