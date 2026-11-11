"""Симуляция целой недели БЕЗ Telegram и реального LLM.

Запуск:  python -m commune_secretary.demo
Показывает весь цикл: старт сессии -> приём протокола -> анализ -> личные опросы ->
ответы и переадресация -> дедлайн 21:30 -> публикация актуализированного протокола.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from tests.fake_env import FakeApi, make_callback_update, make_message

from .app import App
from .clock import FakeClock, msk
from .config import Settings
from .llm.mock import MockLLM
from .storage import Repo, connect
from .tg.api import BotApi  # noqa: F401 - контракт; в демо используется FakeApi

CHAT_ID = -1002000
THREAD_ID = 55

PROTOCOL = """ПРОТОКОЛ собрания (вторник)

Присутствовали: Ян, Влад, Яся, Марк
Секретарь: Ян

1. Домофон. Влад купил защёлку, установить планирует в воскресенье.

2. Серия постов про коммунаров для канала. Яся обещала написать первый пост.

3. Кран на кухне капает. Марк сказал, что поменяет прокладку на неделе.

4. Гости из Питера в пятницу, человек 10: пускаем их в Подвал или нет?
   Голосуем?

5. Надо купить новый коврик в прихожую, кто займётся?
"""

USERS = [
    (5001, "Ян", "yan"),
    (5002, "Влад", "vlad"),
    (5003, "Яся", "yasya"),
    (5004, "Марк", "mark"),
]


def _settings(tmp: str) -> Settings:
    return Settings(
        bot_token="demo",
        target_chat_id=CHAT_ID,
        target_thread_id=THREAD_ID,
        db_path=str(Path(tmp) / "demo.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="mock",
        llm_timeout=30,
        use_rich="off",
        live_confirmed=False,
        log_level="INFO",
    )


async def run_demo() -> str:
    tmp = tempfile.mkdtemp(prefix="secretary-demo-")
    clock = FakeClock(msk(2026, 1, 6, 21, 0))  # вторник 21:00 — до старта сессии
    api = FakeApi(bot_username="commune_secretary_bot")
    repo = Repo(connect(_settings(tmp).db_path))
    settings = _settings(tmp)
    llm = MockLLM()
    app = App(settings, repo, api, clock, llm)
    out: list[str] = []

    def say(line: str = "") -> None:
        out.append(line)
        print(line)

    # --- регистрация коммунаров (/start в личке) ---
    for uid, name, uname in USERS:
        api.push_update(
            {
                "update_id": 1000 + uid,
                "message": {
                    "message_id": uid,
                    "date": int(msk(2026, 1, 6, 21, 5).timestamp()),
                    "text": "/start",
                    "from": {"id": uid, "is_bot": False, "first_name": name, "username": uname},
                    "chat": {"id": uid, "type": "private"},
                },
            }
        )
    for u in api.updates[-len(USERS):]:
        await app.handle_update(u)
    api.updates.clear()
    say(f"Зарегистрированы участники: {[m.display_name for m in repo.list_members()]}")

    # --- вторник 22:00: старт сессии ---
    clock.set(msk(2026, 1, 6, 22, 0, 5))
    await app.handle_scheduled(clock.now())
    session = repo.active_session()
    say(f"Сессия #{session.id} началась (вт 22:00), состояние: {session.state.value}")

    # --- протокол поступает в топик в 22:40 ---
    clock.advance(minutes=40)
    upd = make_message(PROTOCOL, user_id=5001, chat_id=CHAT_ID, thread_id=THREAD_ID, message_id=101)
    api.push_update(upd)
    await app.handle_update(upd)
    say("Протокол принят из топика «ИТОГИ собраний»")

    # --- вторник 12:00 следующей недели: анализ и рассылка опросов ---
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    questions = repo.list_questions(session.id)
    say(f"Анализ выполнен: вопросов {len(questions)}; модель: {repo.get_session(session.id).llm_mode}")
    for q in questions:
        who = q.assignee_name or "—"
        say(f"  {q.local_no}. [{q.category.value}] {q.source_text.splitlines()[0][:60]!r} -> {who}")
    polls = repo.list_poll_delivery(session.id)
    say(f"Личные опросы доставлены: {sum(1 for p in polls if p['status'] == 'sent')}/{len(polls)}")

    # --- участники отвечают (inline-кнопки) ---
    for uid, _name, _uname in USERS:
        state = repo.get_ui_state(uid)
        mid = state.get("message_id")
        mine = [q for q in questions if q.assignee_id == uid and not q.not_task and q.category.value == "task"]
        for i, q in enumerate(mine):
            ver = repo.get_question(q.id).version
            codes = ["d", "i", "u", "b"]
            code = codes[i % len(codes)]
            cb = make_callback_update(
                f"q{q.id}:{ver}:st:{code}", user_id=uid, chat_id=uid, message_id=mid,
                update_id=50000 + uid * 10 + q.id,
            )
            api.push_update(cb)
            await app.handle_update(cb)

    # --- переадресация: Яся передаёт «посты» Марку ---
    for q in questions:
        if q.assignee_id == 5003 and q.category.value == "task":
            ver = repo.get_question(q.id).version
            cb = make_callback_update(
                f"q{q.id}:{ver}:fw:0", user_id=5003, chat_id=5003, message_id=repo.get_ui_state(5003)["message_id"],
                update_id=70001,
            )
            api.push_update(cb)
            await app.handle_update(cb)
            mark_uid = 5004
            cb2 = make_callback_update(
                f"q{q.id}:{ver + 1}:to:{mark_uid}", user_id=5003, chat_id=5003,
                message_id=repo.get_ui_state(5003)["message_id"], update_id=70002,
            )
            api.push_update(cb2)
            await app.handle_update(cb2)
            say(f"Переадресация: вопрос {q.local_no} Яся -> Марк")

    answered = sum(1 for q in repo.list_questions(session.id) if q.status.value != "no_answer"
                   and q.category.value == "task")
    say(f"Отвечено на задачи: {answered}")

    # --- ответ после дедлайна не меняет итог ---
    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    late_user = 5002
    late_q = next(
        (q for q in repo.list_questions(session.id) if q.assignee_id == late_user and q.category.value == "task"),
        None,
    )
    if late_q is not None:
        ver = repo.get_question(late_q.id).version
        cb = make_callback_update(
            f"q{late_q.id}:{ver}:st:d", user_id=late_user, chat_id=late_user,
            message_id=repo.get_ui_state(late_user)["message_id"], update_id=80001,
        )
        api.push_update(cb)
        await app.handle_update(cb)
        after = repo.get_question(late_q.id)
        say(f"Ответ в 21:30:00 строго после границы: статус вопроса = {after.status.value} (не изменился)" )

    clock.advance(seconds=1)
    await app.handle_scheduled(clock.now())
    session = repo.get_session(session.id)
    say(f"Дедлайн 21:30: снимок создан, сессия закрыта: state={session.state.value}, published_at={session.published_at is not None}")

    # --- итоговый документ ---
    doc_rows = [o for o in repo.outbox_by_session(session.id) if o["kind"] == "final_protocol"]
    if doc_rows:
        doc = doc_rows[0]["payload"]
        say("")
        say("=== ИТОГОВЫЙ ПРОТОКОЛ ===")
        say(doc["text"])
        say("=== КОНЕЦ ДОКУМЕНТА ===")
        say("")
        say(f"Отправлен в топик методом: отправок sendMessage={len(api.messages(CHAT_ID, 'sendMessage'))}, "
            f"sendDocument={len(api.messages(CHAT_ID, 'sendDocument'))}")
    return "\n".join(out)


def main() -> None:
    import asyncio

    asyncio.run(run_demo())


if __name__ == "__main__":
    main()
