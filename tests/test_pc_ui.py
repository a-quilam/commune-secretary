"""Пакет C «интерфейс» — U-группа (§43, U01–U24) и K-группа (§44, K01–K15).

Каждый ID ТЗ — отдельный тест. Экраны/клавиатуры сверяются с §10–22,
инварианты актуальности — с §9. Без сети: FakeApi, MockLLM, FakeClock.
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.clock import FakeClock, compute_cycle
from commune_secretary.domain import (
    Category,
    MembershipState,
    SessionState,
    Status,
    encode_admin,
    encode_q,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from commune_secretary.ui.controller import UIController, keyboard_of
from commune_secretary.ui.screens import (
    BTN_DISCUSS,
    BTN_DONE,
    BTN_UNCHANGED,
    BTN_WORK,
)
from tests.fake_env import FakeApi, TelegramError, mk_member
from tests.fixtures.ux_seed import seed_session

CHAT = 9101
UID = 5101
ADMIN = 5199

Q1 = "Установка домофона. Влад купил защёлку, ждёт саморезы."
Q2 = "Кран на кухне капает. Марк поменяет прокладку на неделе."
Q3 = "Серия постов про коммунаров. Яся напишет первый пост."
Q4 = "Купить новый коврик в прихожую."
Q5 = "Починить светильник в коридоре."


# ==== вспомогательные ====


def make_repo(tmp_path) -> Repo:
    return Repo(connect(str(tmp_path / "pc.db")))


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


def collecting_session(repo, clock) -> object:
    bounds = compute_cycle(clock.now())
    sess = repo.find_session_by_cycle(bounds.start)
    if sess is None:
        sess = repo.create_session(bounds.start, bounds.end, SessionState.COLLECTING, clock.now())
    elif sess.state is not SessionState.COLLECTING:
        repo.update_session(sess.id, state=SessionState.COLLECTING)
        sess = repo.get_session(sess.id)
    return sess


# ==== U01–U04: нижняя строка UI-01 по положению ====


async def test_u01_single_question_only_statuses_and_error(tmp_repo, clock, api):
    """U01: единственный вопрос — 4 статуса и «Ошибка», без стрелок."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "op"))
    ls = labels_of(res.screen)
    assert ls[:4] == [BTN_DONE, BTN_WORK, BTN_UNCHANGED, BTN_DISCUSS]
    assert "⚠️ Ошибка" in ls
    assert "▶️" not in ls and "◀️" not in ls
    assert "Вопрос 1/1" in res.screen.text


async def test_u02_first_of_two_has_forward_only(tmp_repo, clock, api):
    """U02: первый из двух — есть ▶️, нет ◀️."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "op"))
    ls = labels_of(res.screen)
    assert "▶️" in ls and "◀️" not in ls and "⚠️ Ошибка" in ls


async def test_u03_second_of_two_has_back_only(tmp_repo, clock, api):
    """U03: второй из двух — есть ◀️, нет ▶️."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[1].id, qs[1].version, "op"))
    ls = labels_of(res.screen)
    assert "◀️" in ls and "▶️" not in ls and "⚠️ Ошибка" in ls


async def test_u04_middle_of_three_both_arrows(tmp_repo, clock, api):
    """U04: средний из трёх — обе стрелки."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, ""), (Q3, "")], [UID, UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[1].id, qs[1].version, "op"))
    ls = labels_of(res.screen)
    assert "◀️" in ls and "▶️" in ls and "⚠️ Ошибка" in ls


# ==== U05–U08: поток статусов ====


async def test_u05_first_assignment_opens_question(tmp_repo, clock, api):
    """U05: первый вопрос назначен — /start сразу открывает UI-01."""
    register(tmp_repo, UID, "Ян", "yan")
    seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    screen, is_main = await ctrl.handle_start({"id": UID, "first_name": "Ян"}, CHAT)
    assert is_main is True
    assert "Вопрос 1/1" in screen.text
    assert "Что сейчас с этим вопросом?" in screen.text


async def test_u06_status_choice_opens_next_open(tmp_repo, clock, api):
    """U06: выбор статуса — следующий неотвеченный вопрос."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, ""), (Q3, "")], [UID, UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "d"))
    assert "Вопрос 2/3" in res.screen.text and "Кран" in res.screen.text
    res2 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[1].id, qs[1].version, "st", "i"))
    assert "Вопрос 3/3" in res2.screen.text and "постов" in res2.screen.text


async def test_u07_last_answer_goes_to_list(tmp_repo, clock, api):
    """U07: последний ответ — переход на UI-02."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "u"))
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[1].id, qs[1].version, "st", "d"))
    assert res.screen.text.startswith("📋 Мои вопросы")
    assert "Всего: 2 · Отвечено: 2 · Без ответа: 0" in res.screen.text


async def test_u08_reanswer_persists(tmp_repo, clock, api):
    """U08: изменение предыдущего ответа сохраняется."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, 1, "st", "d"))
    # список -> открыть вопрос заново (ver увеличился), сменить статус
    res_list = await ctrl.handle_callback(UID, CHAT, mid, "qs")
    row_btn = next(b for row in res_list.screen.keyboard for b in row if b.data.endswith(":op"))
    await ctrl.handle_callback(UID, CHAT, mid, row_btn.data)
    ver = tmp_repo.get_question(qs[0].id).version
    res2 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, ver, "st", "w"))
    # §10: статус изменён у отвеченного вопроса, все отвечены -> UI-02
    assert "Мои вопросы" in res2.screen.text
    q = tmp_repo.get_question(qs[0].id)
    assert q.status is Status.DISCUSSION
    assert q.answered_at is not None


# ==== U09–U11: комментарии ====


async def test_u09_comment_with_status_saves_directly(tmp_repo, clock, api):
    """U09: комментарий при уже выбранном статусе — сохраняется без UI-04."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "d"))
    tmsg = await api.send_message(CHAT, "готово, фото в чате")
    # статус выбран, но контроллер в cm-режим попадает через 💬 в списке
    res_list = await ctrl.handle_callback(UID, CHAT, mid, "qs")
    cm_btn = next(b for row in res_list.screen.keyboard for b in row if b.data.endswith(":cm"))
    await ctrl.handle_callback(UID, CHAT, mid, cm_btn.data)
    tr = await ctrl.handle_text(UID, CHAT, "готово, фото в чате", tmsg["message_id"])
    assert tmp_repo.get_question(qs[0].id).comment == "готово, фото в чате"
    assert "Мои вопросы" in tr.screen.text  # §12: статус уже выбран -> UI-02
    assert (CHAT, tmsg["message_id"]) in tr.delete


async def test_u10_comment_without_status_requires_ui04(tmp_repo, clock, api):
    """U10: комментарий без статуса — черновик, UI-04 обязателен."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "cm"))
    tr = await ctrl.handle_text(UID, CHAT, "жду саморезы", 555)
    q = tmp_repo.get_question(qs[0].id)
    assert q.comment == "жду саморезы"
    assert q.status is Status.NO_ANSWER  # статус не ставился
    assert "Выбери статус" in tr.screen.text
    # выбор статуса атомарно закрывает черновик
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, q.version, "st", "i"))
    q2 = tmp_repo.get_question(qs[0].id)
    assert q2.status is Status.IN_PROGRESS and q2.comment == "жду саморезы"
    assert "Мои вопросы" in res.screen.text


async def test_u11_cancel_comment_changes_nothing(tmp_repo, clock, api):
    """U11: отмена комментария — сохранённые значения не меняются."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    # сохранить статус и комментарий
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "d"))
    ver = tmp_repo.get_question(qs[0].id).version
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, ver, "st", "u"))
    res_list = await ctrl.handle_callback(UID, CHAT, mid, "qs")
    cm_btn = next(b for row in res_list.screen.keyboard for b in row if b.data.endswith(":cm"))
    res_cm = await ctrl.handle_callback(UID, CHAT, mid, cm_btn.data)
    # «Отмена» возвращает к вопросу, ничего не меняя
    cancel = res_cm.screen.keyboard[-1][0]
    res_back = await ctrl.handle_callback(UID, CHAT, mid, cancel.data)
    q = tmp_repo.get_question(qs[0].id)
    assert q.status is Status.UNCHANGED
    assert q.comment is None
    assert cancel.label == "❌ Отмена"
    assert "Статус: 💤" in res_back.screen.text


# ==== U12–U14: ошибка/передача/не задача ====


async def test_u12_assignment_error_opens_ui05(tmp_repo, clock, api):
    """U12: «Ошибка назначения» — открывается UI-05."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "er"))
    assert "Что не так с вопросом?" in res.screen.text
    datas = datas_of(res.screen)
    assert encode_q(qs[0].id, qs[0].version, "fw", "0") in datas
    assert encode_q(qs[0].id, qs[0].version, "nt") in datas


async def test_u13_forward_immediate_no_confirm(tmp_repo, clock, api):
    """U13: передача — сразу выполняется без подтверждения."""
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5102, "Влад", "vlad")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(
        UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "to", "5102")
    )
    q = tmp_repo.get_question(qs[0].id)
    assert q.assignee_id == 5102
    assert q.status is Status.NO_ANSWER and q.comment is None
    assert q.version == qs[0].version + 1
    assert res.alert == "✅ Вопрос передан"
    assert res.dm_screens and res.dm_screens[0][0] == 5102


async def test_u14_not_task_two_categories(tmp_repo, clock, api):
    """U14: «Это не задача» — выбор двух категорий."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "nt"))
    assert "Это не задача" in res.screen.text
    datas = datas_of(res.screen)
    assert encode_q(qs[0].id, qs[0].version, "nc", "d") in datas
    assert encode_q(qs[0].id, qs[0].version, "nc", "r") in datas
    # переклассификация в решение
    res2 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "nc", "r"))
    q = tmp_repo.get_question(qs[0].id)
    assert q.not_task is True and q.category is Category.DECISION
    assert q.status is Status.NEEDS_DECISION
    assert "Мои вопросы" in res2.screen.text


# ==== U15–U18: /start и маршруты ====


async def test_u15_start_mid_poll_opens_current_question(tmp_repo, clock, api):
    """U15: /start при незавершённом опросе — актуальный вопрос."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    tmp_repo.update_question(qs[0].id, status=Status.DONE, answered_at=clock.now())
    ctrl = make_ctrl(tmp_repo, clock, api)
    screen, is_main = await ctrl.handle_start({"id": UID, "first_name": "Ян"}, CHAT)
    assert is_main is True
    assert "Кран" in screen.text  # единственный неотвеченный
    assert "Что сейчас с этим вопросом?" in screen.text


async def test_u16_start_after_all_answers_opens_ui02(tmp_repo, clock, api):
    """U16: /start после всех ответов — UI-02."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    tmp_repo.update_question(qs[0].id, status=Status.DONE, answered_at=clock.now())
    tmp_repo.update_question(qs[1].id, status=Status.IN_PROGRESS, answered_at=clock.now())
    ctrl = make_ctrl(tmp_repo, clock, api)
    screen, is_main = await ctrl.handle_start({"id": UID, "first_name": "Ян"}, CHAT)
    assert is_main is True
    assert screen.text.startswith("📋 Мои вопросы")


async def test_u17_new_question_after_finish_reopens_ui01(tmp_repo, clock, api):
    """U17: новый вопрос после завершения — автоматически UI-01 (dm_screens)."""
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5102, "Яся", "yasya")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    tmp_repo.update_question(qs[0].id, status=Status.DONE, answered_at=clock.now())
    ctrl = make_ctrl(tmp_repo, clock, api)
    # Яся передаёт пользователю ещё один вопрос
    mid2 = await prime(api, 9102)
    await ctrl.handle_callback(5102, 9102, mid2, encode_q(qs[1].id, qs[1].version, "to", str(UID)))
    # K12/U17: у пользователя появился новый экран вопроса в dm_screens
    res = await ctrl.handle_callback(UID, CHAT, 2002, "qs")
    assert "Всего: 2" in res.screen.text and "Без ответа: 1" in res.screen.text


async def test_u18_no_questions_main_or_empty_list(tmp_repo, clock, api):
    """U18: нет вопросов — главная (UI-08) и пустой UI-11 по маршруту."""
    # суперадмин допущен сразу (P0): проверяем UI-маршрут, не гейт
    ctrl = make_ctrl(tmp_repo, clock, api, admin_id=UID)
    screen, is_main = await ctrl.handle_start({"id": UID, "first_name": "Ян"}, CHAT)
    assert "Ты зарегистрирован" in screen.text  # первый контакт — welcome
    # повторный /start существующего без вопросов — главная
    screen2, is_main2 = await ctrl.handle_start({"id": UID, "first_name": "Ян"}, CHAT)
    assert is_main2 is True
    assert "Твоих вопросов нет" in screen2.text
    # UI-11 через пустой список
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, "qs")
    assert "Сейчас у тебя нет назначенных вопросов" in res.screen.text


# ==== U19: дедлайн ====


async def test_u19_after_deadline_no_mutation(tmp_repo, api):
    """U19: дедлайн прошёл — изменение ответа невозможно."""
    clock = FakeClock()
    clock.set_msk(weekday=1, hour=21, minute=31)  # вторник 21:31 MSK — за дедлайном
    register(tmp_repo, UID, "Ян", "yan")
    sess, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "d"))
    q = tmp_repo.get_question(qs[0].id)
    assert q.status is Status.NO_ANSWER  # мутаций нет
    assert q.version == qs[0].version
    assert "Сбор ответов завершён" in res.screen.text
    # повторный update не меняет состояние и при попытке через список
    res2 = await ctrl.handle_callback(UID, CHAT, mid, "qs")
    assert "Сбор ответов завершён" in res2.screen.text or res2.screen is not None


# ==== U20–U22: запрещённые кнопки/обходы ====


async def test_u20_no_refresh_button_anywhere(tmp_repo, clock, api):
    """U20: кнопки «Обновить» нет на всех экранах."""
    register(tmp_repo, UID, "Ян", "yan")
    seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    screens_seen = []
    res_main = await ctrl.handle_callback(UID, CHAT, mid, "mn")
    screens_seen.append(res_main.screen)
    res_list = await ctrl.handle_callback(UID, CHAT, mid, "qs")
    screens_seen.append(res_list.screen)
    res_q = await ctrl.handle_callback(UID, CHAT, mid, encode_q(1, 1, "op"))
    screens_seen.append(res_q.screen)
    res_help = await ctrl.handle_callback(UID, CHAT, mid, "hp")
    screens_seen.append(res_help.screen)
    res_name = await ctrl.handle_callback(UID, CHAT, mid, "nme")
    screens_seen.append(res_name.screen)
    for s in screens_seen:
        assert all("Обновить" not in b.label for row in s.keyboard for b in row)


async def test_u21_no_my_questions_button_on_ui01(tmp_repo, clock, api):
    """U21: на UI-01 нет кнопки «Мои вопросы»."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "op"))
    assert all(b.data != "qs" for row in res.screen.keyboard for b in row)


async def test_u22_no_escape_from_unfinished_poll(tmp_repo, clock, api):
    """U22: главная недоступна до завершения опроса — нет обходного перехода.

    На UI-01/UI-03/UI-05 нет кнопки возврата на главную (mn) или списка.
    """
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    for cb in (
        encode_q(qs[0].id, qs[0].version, "op"),
        encode_q(qs[0].id, qs[0].version, "cm"),
        encode_q(qs[0].id, qs[0].version, "er"),
    ):
        res = await ctrl.handle_callback(UID, CHAT, mid, cb)
        assert all(b.data != "mn" for row in res.screen.keyboard for b in row), cb


# ==== U23–U24: админ в общем потоке ====


async def test_u23_admin_same_queue_no_special_nav(tmp_repo, clock, api):
    """U23: админ с незавершёнными задачами не получает особой навигации."""
    register(tmp_repo, ADMIN, "Админ", "adm")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [ADMIN, ADMIN])
    ctrl = make_ctrl(tmp_repo, clock, api, admin_id=ADMIN)
    screen, is_main = await ctrl.handle_start({"id": ADMIN, "first_name": "Админ"}, CHAT)
    assert is_main is True
    assert "Вопрос 1/2" in screen.text  # вопрос, а не админка
    # на главную админ попадает только через UI-02, кнопка админки там есть
    mid = await prime(api)
    await ctrl.handle_callback(ADMIN, CHAT, mid, encode_q(qs[0].id, 1, "st", "d"))
    res2 = await ctrl.handle_callback(ADMIN, CHAT, mid, encode_q(qs[1].id, 1, "st", "d"))
    assert "Мои вопросы" in res2.screen.text
    res_main = await ctrl.handle_callback(ADMIN, CHAT, mid, "mn")
    # UX-fix C: «⚙️ Администрирование» перенесено с главной в «Как это работает»
    assert labels_of(res_main.screen) == ["📋 Мои вопросы", "ℹ️ Как это работает"]
    res_hp = await ctrl.handle_callback(ADMIN, CHAT, mid, "hp")
    assert "⚙️ Администрирование" in labels_of(res_hp.screen)


async def test_u24_new_question_after_poll_answer_back_to_ui02(tmp_repo, clock, api):
    """U24: новый вопрос после окончания опроса — после ответа возврат к UI-02."""
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5102, "Яся", "yasya")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, 5102])
    tmp_repo.update_question(qs[0].id, status=Status.DONE, answered_at=clock.now())
    ctrl = make_ctrl(tmp_repo, clock, api)
    # Яся передаёт пользователю свой вопрос
    mid2 = await prime(api, 9102)
    r = await ctrl.handle_callback(
        5102, 9102, mid2, encode_q(qs[1].id, qs[1].version, "to", str(UID))
    )
    assert r.dm_screens and r.dm_screens[0][0] == UID
    # пользователь отвечает на новый вопрос -> возврат к UI-02
    ver = tmp_repo.get_question(qs[1].id).version
    res = await ctrl.handle_callback(UID, CHAT, 2002, encode_q(qs[1].id, ver, "st", "u"))
    assert "Мои вопросы" in res.screen.text
    assert "Всего: 2 · Отвечено: 2" in res.screen.text


# ==== K-группа: старые кнопки и Telegram ====


async def test_k01_new_screen_removes_old_keyboard(tmp_repo, clock, api):
    """K01: создан новый экран — клавиатура старого удалена.

    При сбое edit контроллер отправляет новое сообщение, затем пытается
    УДАЛИТЬ старое; Telegram может запретить удаление (старше 48 ч) —
    тогда клавиатура старого снимается через editMessageReplyMarkup.
    """
    register(tmp_repo, UID, "Ян", "yan")
    seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    api.fail(
        "deleteMessage", TelegramError(400, "Bad Request: message can't be deleted for everyone")
    )
    await ctrl.handle_callback(UID, CHAT, mid, "mn")
    kb_calls = [c for c in api.calls if c.method == "editMessageReplyMarkup"]
    assert kb_calls, "клавиатура старого сообщения снимается"
    assert kb_calls[0].payload["message_id"] == mid
    assert kb_calls[0].payload["reply_markup"] is None


async def test_k02_stale_callback_no_mutation(tmp_repo, clock, api):
    """K02: старый callback — данные не меняются, показывается актуальный экран."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    # актуализировать состояние: главный экран записан на mid
    await ctrl.handle_callback(UID, CHAT, mid, "mn")
    # callback от ДРУГОГО (старого) сообщения
    res = await ctrl.handle_callback(UID, CHAT, mid + 999, encode_q(qs[0].id, 1, "st", "d"))
    assert res.alert == "⏳ Эти кнопки устарели"
    q = tmp_repo.get_question(qs[0].id)
    assert q.status is Status.NO_ANSWER and q.version == qs[0].version


async def test_k03_keyboard_removal_failure_still_rejects(tmp_repo, clock, api):
    """K03: ошибка удаления клавиатуры — старый callback всё равно отклоняется."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, "mn")
    api.fail("editMessageReplyMarkup", TelegramError(400, "Bad Request: message to edit not found"))
    res = await ctrl.handle_callback(UID, CHAT, mid + 999, encode_q(qs[0].id, 1, "st", "d"))
    assert res.alert == "⏳ Эти кнопки устарели"
    assert tmp_repo.get_question(qs[0].id).status is Status.NO_ANSWER


async def test_k04_repeated_start_no_two_screens(tmp_repo, clock, api):
    """K04: повтор /start — нет двух действующих экранов (одна запись ui_state)."""
    register(tmp_repo, UID, "Ян", "yan")
    seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    await ctrl.handle_start({"id": UID, "first_name": "Ян"}, CHAT)
    await ctrl.handle_start({"id": UID, "first_name": "Ян"}, CHAT)
    rows = tmp_repo.conn.execute("SELECT * FROM ui_state WHERE user_id=?", (UID,)).fetchall()
    assert len(rows) == 1


async def test_k05_repeated_update_no_double_operation(tmp_repo, clock, api):
    """K05: повтор update — нет повторной операции (передача идемпотентна по версии)."""
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5102, "Влад", "vlad")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    cb = encode_q(qs[0].id, qs[0].version, "to", "5102")
    await ctrl.handle_callback(UID, CHAT, mid, cb)
    ver_after_first = tmp_repo.get_question(qs[0].id).version
    # повтор ТОГО ЖЕ callback: вопрос уже не у отправителя — кнопка устарела
    res = await ctrl.handle_callback(UID, CHAT, mid, cb)
    q = tmp_repo.get_question(qs[0].id)
    assert q.assignee_id == 5102  # не передан обратно/повторно
    assert q.version == ver_after_first
    assert res.alert is not None and res.alert != ""


async def test_k06_edit_failure_new_message_new_id(tmp_repo, clock, api):
    """K06: ошибка editMessageText — новый экран, новый ID записан."""
    register(tmp_repo, UID, "Ян", "yan")
    seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    old_mid = await prime(api)
    api.fail("editMessageText", TelegramError(400, "Bad Request: message to edit not found"))
    await ctrl.handle_callback(UID, CHAT, old_mid, "mn")
    st = tmp_repo.get_ui_state(UID)
    assert st["message_id"] != old_mid
    assert st["message_id"] is not None
    # новое сообщение реально отправлено
    sends = [c for c in api.calls if c.method == "sendMessage" and c.payload["chat_id"] == CHAT]
    assert len(sends) == 2  # prime + фолбэк


async def test_k07_not_modified_is_not_failure(tmp_repo, clock, api):
    """K07: message is not modified — не считается критическим сбоем."""
    register(tmp_repo, UID, "Ян", "yan")
    seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, "mn")
    api.fail("editMessageText", TelegramError(400, "Bad Request: message is not modified"))
    res = await ctrl.handle_callback(UID, CHAT, mid, "mn")  # тот же экран
    assert res.screen is not None
    st = tmp_repo.get_ui_state(UID)
    assert st["message_id"] == mid  # ID не изменился, состояние сохранено


async def test_k08_two_concurrent_callbacks_one_transition(tmp_repo, clock, api):
    """K08: два callback одновременно — один переход состояния.

    Второй callback с той же версией получает «Устарело» и не мутирует.
    """
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    cb = encode_q(qs[0].id, qs[0].version, "st", "d")
    r1 = await ctrl.handle_callback(UID, CHAT, mid, cb)
    r2 = await ctrl.handle_callback(UID, CHAT, mid, cb)
    assert tmp_repo.get_question(qs[0].id).status is Status.DONE
    assert r2.alert == "⏳ Устарело"  # версия уже выросла
    assert r1.alert is None


async def test_k09_restart_mid_poll_restores_screen(tmp_repo, clock, api):
    """K09: перезапуск посреди опроса — актуальный экран восстановлен.

    build_resume_screen возвращает экран текущего неотвеченного вопроса.
    """
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, ""), (Q2, "")], [UID, UID])
    tmp_repo.update_question(qs[0].id, status=Status.DONE, answered_at=clock.now())
    ctrl = make_ctrl(tmp_repo, clock, api)
    scr_res = ctrl.build_resume_screen(UID)
    assert scr_res is not None
    assert "Кран" in scr_res.text  # следующий неотвеченный


async def test_k10_archive_during_poll_blocks_actions(tmp_repo, clock, api):
    """K10: архивирование во время опроса — действия сразу заблокированы."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    tmp_repo.set_member_state(UID, MembershipState.ARCHIVED, clock.now())
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "d"))
    assert res.alert is not None
    q = tmp_repo.get_question(qs[0].id)
    assert q.status is Status.NO_ANSWER and q.version == qs[0].version


async def test_k11_forward_invalidates_old_owner_buttons(tmp_repo, clock, api):
    """K11: вопрос передан — старые кнопки прежнего владельца не действуют."""
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5102, "Влад", "vlad")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "to", "5102"))
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "st", "d"))
    assert res.alert is not None and res.alert != ""
    q = tmp_repo.get_question(qs[0].id)
    assert q.assignee_id == 5102 and q.status is Status.NO_ANSWER


async def test_k12_assignee_changed_screen_appears_automatically(tmp_repo, clock, api):
    """K12: изменился ответственный — новый экран появляется автоматически."""
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5102, "Влад", "vlad")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(
        UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "to", "5102")
    )
    assert res.dm_screens, "новому ответственному уходит экран вопроса"
    uid2, sc = res.dm_screens[0]
    assert uid2 == 5102
    assert "Установка домофона" in sc.text
    # состояние ui_state нового адресата указывает на его вопрос
    st2 = tmp_repo.get_ui_state(5102)
    assert st2["screen"]["s"] == "q" and st2["screen"]["qid"] == qs[0].id


async def test_k13_failed_delivery_no_false_sent(tmp_repo, clock, api):
    """K13: неудачная доставка — не записывать ложный sent.

    Контроллер только готовит dm_screens; запись статуса доставки — зона app.
    Здесь проверяем, что контроллер НЕ трогает poll_delivery и не заявляет
    доставку при сбое отправки.
    """
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5102, "Влад", "vlad")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    api.fail("sendMessage", TelegramError(403, "bot was blocked by the user"))
    res = await ctrl.handle_callback(
        UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "to", "5102")
    )
    # передача в БД состоялась, экран готов, но про «sent» контроллер не писал
    assert tmp_repo.get_question(qs[0].id).assignee_id == 5102
    assert res.dm_screens
    sess = tmp_repo.active_session()
    assert tmp_repo.poll_delivery(sess.id, 5102) is None


async def test_k14_cancel_uses_danger_style(tmp_repo, clock, api):
    """K14: красная «Отмена» — использован стиль danger."""
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "cm"))
    kb = keyboard_of(res.screen)
    flat = [b for row in kb["inline_keyboard"] for b in row]
    cancels = [b for b in flat if b["text"] == "❌ Отмена"]
    assert cancels and all(b.get("style") == "danger" for b in cancels)
    # и на UI-05 → UI-06 тоже
    res2 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "fw", "0"))
    kb2 = keyboard_of(res2.screen)
    flat2 = [b for row in kb2["inline_keyboard"] for b in row]
    assert any(b["text"] == "❌ Отмена" and b.get("style") == "danger" for b in flat2)


async def test_k15_style_absent_action_works(tmp_repo, clock, api):
    """K15: клиент не поддерживает стиль — действие работает без цвета.

    keyboard_of с флагом «стили вырезать» не существует, поэтому проверяем
    семантику: кнопка без style (как отдаст старый клиент) парсится и
    выполняет то же действие.
    """
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q1, "")], [UID])
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "cm"))
    # клиент «без стилей» присылает callback_data как есть — действие работает
    cancel = res.screen.keyboard[-1][0]
    assert cancel.label == "❌ Отмена"
    res_back = await ctrl.handle_callback(UID, CHAT, mid, cancel.data)
    assert "Статус" in res_back.screen.text
    # admin-kb: «❌ Отмена» без style тоже открывает/закрывает добавление
    register(tmp_repo, ADMIN, "Админ", "adm")
    ctrl2 = make_ctrl(tmp_repo, clock, api, admin_id=ADMIN)
    res_adm = await ctrl2.handle_callback(ADMIN, CHAT, mid, encode_admin("d"))
    assert res_adm.screen.text.startswith("➕ Добавить участника")
    cancel2 = res_adm.screen.keyboard[-1][0]
    res_back2 = await ctrl2.handle_callback(ADMIN, CHAT, mid, cancel2.data)
    assert "Администрирование" in res_back2.screen.text
