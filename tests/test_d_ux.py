"""Группа D: UX и переадресация — экраны, контроллер, устаревшие кнопки.

Без сети: FakeApi как UIClientPort, MockLLM, время через FakeClock.
Проверяются значения в БД и тексты экранов, а не только отсутствие исключений.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from commune_secretary.domain import Status, encode_q
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo
from commune_secretary.ui.controller import UIController
from tests.fake_env import FakeApi, mk_member
from tests.fixtures.ux_seed import seed_session

CHAT = 9001  # личный чат пользователя
UID = 5001

Q_DOMOFON = (
    "Установка домофона. Влад купил защёлку, установить планирует в воскресенье, ждёт саморезы."
)
Q_KRAN = "Кран на кухне капает. Марк сказал, что поменяет прокладку на неделе."
Q_POSTY = "Серия постов про коммунаров для канала. Яся обещала написать первый пост ещё до НГ."
Q_KOVRIK = "Надо купить новый коврик в прихожую и повесить зеркало, кто займётся?"
Q_KRYLCO = "Обсудим ремонт крыльца на собрании в субботу."


def make_ctrl(repo, clock, api: FakeApi, llm=None) -> UIController:
    return UIController(repo, clock, llm or MockLLM(), api, group_chat_id=-1002000)


def register(repo, uid: int, name: str, username: str | None = None):
    repo.upsert_member(mk_member(uid, name, username), datetime.now(tz=UTC))


async def prime(api: FakeApi, chat: int = CHAT) -> int:
    """Создать «основное сообщение» пользователя, которое потом редактируется."""
    return (await api.send_message(chat, "основной экран"))["message_id"]


# 1. /start: регистрация и ровно одно основное сообщение


async def test_start_creates_single_ui_state(tmp_repo, clock, api):
    ctrl = make_ctrl(tmp_repo, clock, api)
    screen, _is_main = await ctrl.handle_start(
        {"id": UID, "first_name": "Ян", "last_name": "Иванов", "username": "yan"}, CHAT
    )
    assert "Ты зарегистрирован" in screen.text
    assert "Ян Иванов" in screen.text
    rows = tmp_repo.conn.execute("SELECT * FROM ui_state WHERE user_id=?", (UID,)).fetchall()
    assert len(rows) == 1
    # Отправкой занимается app._send_screen, а не контроллер: message_id здесь
    # ещё None (экран ждёт отправки), сам контроллер ничего не шлёт.
    assert rows[0]["message_id"] is None
    assert len(api.calls) == 0, "handle_start не отправляет сообщения сам"
    m = tmp_repo.get_member(UID)
    assert m.display_name == "Ян Иванов"
    assert m.username == "yan"
    # повторный /start не плодит записей ui_state
    await ctrl.handle_start({"id": UID, "first_name": "Ян", "username": "yan"}, CHAT)
    rows = tmp_repo.conn.execute("SELECT * FROM ui_state WHERE user_id=?", (UID,)).fetchall()
    assert len(rows) == 1


# 2. главный экран считает вопросы


async def test_main_screen_counts(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(
        tmp_repo,
        clock,
        [(Q_DOMOFON, ""), (Q_KRAN, ""), (Q_POSTY, ""), (Q_KOVRIK, "")],
        [UID, UID, UID, UID],
    )
    tmp_repo.update_question(qs[0].id, status=Status.DONE, answered_at=clock.now())
    tmp_repo.update_question(qs[1].id, status=Status.IN_PROGRESS, answered_at=clock.now())
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, "mn")
    t = res.screen.text
    assert "Твои вопросы: 4" in t
    assert "Отвечено: 2" in t
    assert "Без ответа: 2" in t
    assert "До собрания: вторник, 21:30" in t
    labels = [b.label for row in res.screen.keyboard for b in row]
    assert "📋 Мои вопросы" in labels and "ℹ️ Как это работает" in labels


# 3-4. навигация по очереди


async def test_next_question_nx(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(
        tmp_repo,
        clock,
        [(Q_DOMOFON, ""), (Q_KRAN, ""), (Q_POSTY, ""), (Q_KOVRIK, "")],
        [UID, UID, UID, UID],
    )
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[0].id, qs[0].version, "nx"))
    assert "Вопрос 2/4" in res.screen.text
    assert "Кран на кухне" in res.screen.text


async def test_prev_question_pv(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(
        tmp_repo,
        clock,
        [(Q_DOMOFON, ""), (Q_KRAN, ""), (Q_POSTY, ""), (Q_KOVRIK, "")],
        [UID, UID, UID, UID],
    )
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(qs[1].id, qs[1].version, "pv"))
    assert "Вопрос 1/4" in res.screen.text
    assert "Установка домофона" in res.screen.text


# 5. выбор статуса применяется немедленно


async def test_status_done_updates_db(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, ""), (Q_KRAN, "")], [UID, UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "st", "d"))
    q = tmp_repo.get_question(q1.id)
    assert q.status == Status.DONE
    assert q.answered_at is not None
    assert q.version == q1.version + 1
    assert "Статус: ✅" in res.screen.text


# 6. смена статуса и устаревшая кнопка


async def test_stale_version_alert_no_mutation(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, ""), (Q_KRAN, "")], [UID, UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "st", "d"))
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version + 1, "st", "i"))
    assert tmp_repo.get_question(q1.id).status == Status.IN_PROGRESS
    # старая кнопка (версия 1) больше не работает
    res3 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "st", "d"))
    assert res3.alert is not None and "Устарело" in res3.alert
    q = tmp_repo.get_question(q1.id)
    assert q.status == Status.IN_PROGRESS
    assert q.version == q1.version + 2  # мутаций нет


# 7. комментарий через текстовый ввод


async def test_comment_saved(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, "")], [UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "cm"))
    assert "Напиши комментарий обычным сообщением" in res.screen.text
    assert tmp_repo.get_ui_state(UID)["screen"]["s"] == "cm"
    tmsg = await api.send_message(CHAT, "защёлка стоит, саморезы доехали")
    tr = await ctrl.handle_text(UID, CHAT, "защёлка стоит, саморезы доехали", tmsg["message_id"])
    assert tmp_repo.get_question(q1.id).comment == "защёлка стоит, саморезы доехали"
    assert tr.consumed is True
    assert tr.keep_user_message is False
    assert (CHAT, tmsg["message_id"]) in tr.delete
    assert "Статус" in tr.screen.text  # вернулись на экран вопроса


# 8. ошибка хранилища: текст пользователя сохраняется


class BrokenRepo(Repo):
    def update_question(self, qid, **fields):
        raise sqlite3.OperationalError("database is locked")


async def test_comment_save_error_keeps_user_message(tmp_repo, clock, api):
    repo = BrokenRepo(tmp_repo.conn)
    register(repo, UID, "Ян", "yan")
    _, qs = seed_session(repo, clock, [(Q_DOMOFON, "")], [UID])
    q1 = repo.get_question(qs[0].id)
    ctrl = make_ctrl(repo, clock, api)
    await prime(api)
    await ctrl.handle_callback(UID, CHAT, 1001, encode_q(q1.id, q1.version, "cm"))
    tmsg = await api.send_message(CHAT, "защёлка стоит")
    tr = await ctrl.handle_text(UID, CHAT, "защёлка стоит", tmsg["message_id"])
    assert tr.keep_user_message is True
    assert tr.consumed is True
    assert tr.screen is not None
    assert tr.screen.alert is not None and "Не получилось сохранить" in tr.screen.alert
    assert "Напиши комментарий" in tr.screen.text  # режим ввода остался
    assert repo.get_question(q1.id).comment is None  # ничего не записано


# 9-10. список участников и пагинация


async def test_members_screen_page0(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    for i in range(10):
        register(tmp_repo, 6001 + i, f"Сосед{i}")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, "")], [UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "fw", "0"))
    assert "Кому передать вопрос" in res.screen.text
    assert "Страница 1 из 2" in res.screen.text
    tos = [b for row in res.screen.keyboard for b in row if ":to:" in b.data]
    assert len(tos) == 8  # 8 на страницу
    assert all(b.data == encode_q(q1.id, q1.version, "to", b.data.split(":")[-1]) for b in tos)


async def test_members_pagination_bounds(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    for i in range(10):
        register(tmp_repo, 6001 + i, f"Сосед{i}")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, "")], [UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res2 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "fw", "1"))
    tos2 = [b for row in res2.screen.keyboard for b in row if ":to:" in b.data]
    assert len(tos2) == 2
    uids = {b.data.split(":")[-1] for b in tos2}
    assert uids == {"6009", "6010"}  # вторая страница — последние по алфавиту
    # за последнюю страницу не выходит
    res3 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "fw", "5"))
    assert res3.alert is not None and "страниц" in res3.alert
    assert "Страница 2 из 2" in res3.screen.text
    tos3 = [b for row in res3.screen.keyboard for b in row if ":to:" in b.data]
    assert len(tos3) == 2


# 11. передача вопроса другому участнику


async def test_forward_to_member(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5003, "Влад", "vlad")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, ""), (Q_KRAN, "")], [UID, UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "to", "5003"))
    q = tmp_repo.get_question(q1.id)
    assert q.assignee_id == 5003
    assert q.status == Status.NO_ANSWER
    assert q.version == q1.version + 1
    assert q.comment is None
    assert len(q.forward_history) == 1
    assert q.forward_history[0].from_user == UID and q.forward_history[0].to_user == 5003
    assert len(res.dm) == 1
    assert res.dm[0][0] == 5003
    assert "Тебе передали вопрос 1" in res.dm[0][1]
    assert "Установка домофона" in res.dm[0][1]
    assert res.alert is not None and "передан" in res.alert
    # передающего уводит к следующему его вопросу
    assert "Вопрос 1/1" in res.screen.text
    assert "Кран на кухне" in res.screen.text


# 12. циклическая передача A -> B -> A


async def test_forward_cycle_ab(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5002, "Яся", "yasya")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, "")], [UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    r1 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, 1, "to", "5002"))
    assert tmp_repo.get_question(q1.id).assignee_id == 5002
    assert tmp_repo.get_question(q1.id).version == 2
    assert r1.dm[0][0] == 5002
    r2 = await ctrl.handle_callback(5002, CHAT, 2002, encode_q(q1.id, 2, "to", str(UID)))
    q = tmp_repo.get_question(q1.id)
    assert q.assignee_id == UID
    assert q.version == 3
    assert len(q.forward_history) == 2
    assert r2.dm[0][0] == UID


# 13. устаревшие кнопки после передачи


async def test_stale_after_forward(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5003, "Влад", "vlad")
    _, qs = seed_session(tmp_repo, clock, [(Q_DOMOFON, "")], [UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "to", "5003"))
    # старая статусная кнопка у прежнего владельца
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "st", "d"))
    assert res.alert is not None and res.alert != ""
    q = tmp_repo.get_question(q1.id)
    assert q.assignee_id == 5003  # адресат не изменился
    assert q.status == Status.NO_ANSWER  # состояние не изменилось
    assert q.version == q1.version + 1


# 14. «это не задача»


async def test_not_task_marks_and_leaves_queue(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    _, qs = seed_session(tmp_repo, clock, [(Q_KRYLCO, "")], [UID])
    q1 = tmp_repo.get_question(qs[0].id)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    res = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "nt"))
    q = tmp_repo.get_question(q1.id)
    assert q.not_task is True
    assert q.category.value == "decision"  # MockLLM: «обсудим» -> decision
    assert q.status == Status.NEEDS_DECISION
    assert ctrl.user_queue(UID) == []  # вопрос исчез из очереди
    assert "Всё готово" in res.screen.text  # вопросов больше нет


# 15. «всё готово» и реактивация после передачи


async def test_all_done_and_reactivated_by_forward(tmp_repo, clock, api):
    register(tmp_repo, UID, "Ян", "yan")
    register(tmp_repo, 5002, "Яся", "yasya")
    _, qs = seed_session(
        tmp_repo,
        clock,
        [(Q_DOMOFON, ""), (Q_KRAN, ""), (Q_POSTY, "")],
        [UID, UID, 5002],
    )
    q1, q2, q3 = (tmp_repo.get_question(q.id) for q in qs)
    ctrl = make_ctrl(tmp_repo, clock, api)
    mid = await prime(api)
    await ctrl.handle_callback(UID, CHAT, mid, encode_q(q1.id, q1.version, "st", "d"))
    res2 = await ctrl.handle_callback(UID, CHAT, mid, encode_q(q2.id, q2.version, "st", "i"))
    assert "Всё готово" in res2.screen.text
    # новый вопрос передают пользователю — снова есть что отвечать
    await ctrl.handle_callback(5002, CHAT, 2002, encode_q(q3.id, q3.version, "to", str(UID)))
    res_rf = await ctrl.handle_callback(UID, CHAT, mid, "rf")
    assert "Твои вопросы: 3" in res_rf.screen.text
    assert "Без ответа: 1" in res_rf.screen.text


# 16. смена имени


async def test_name_change_flow(tmp_repo, clock, api):
    ctrl = make_ctrl(tmp_repo, clock, api)
    await ctrl.handle_start({"id": UID, "first_name": "Ян", "username": "yan"}, CHAT)
    res = await ctrl.handle_callback(UID, CHAT, 1001, "nme")
    assert "Как тебя записать в протоколе" in res.screen.text
    tmsg = await api.send_message(CHAT, "Вячеслав")
    tr = await ctrl.handle_text(UID, CHAT, "Вячеслав", tmsg["message_id"])
    m = tmp_repo.get_member(UID)
    assert m.display_name == "Вячеслав"
    assert "Ян" in m.name_variants
    assert "Вячеслав" in tr.screen.text
    assert (CHAT, tmsg["message_id"]) in tr.delete
