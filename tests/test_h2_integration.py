"""Группа H2: регресс интеграционного ручного теста Telegram (первые реальные прогоны).

h2_start_double — дубль приветствия при /start: контроллер отправлял welcome
сам, затем app._send_screen отправлял тот же экран вторым сообщением.
Остальные — интеграционные проверки сквозного поведения лички.
"""

from __future__ import annotations

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.storage import Repo
from tests.fake_env import FakeApi

CHAT = -1002000
THREAD = 55
USER = 5001


def make_private_app(
    tmp_path, now=None, llm=None, **settings_extra
) -> tuple[App, Repo, FakeClock, FakeApi]:
    from tests.test_f_scenarios import make_app

    app, repo, clock, api = make_app(tmp_path, now or msk(2026, 1, 13, 12, 0, 5), llm=llm)
    return app, repo, clock, api


def private_start(user_id: int = USER, message_id: int = 101, update_id: int | None = None) -> dict:
    """Update личного /start от нового пользователя."""
    msg = {
        "message_id": message_id,
        "date": int(msk(2026, 1, 13, 12, 0).timestamp()),
        "text": "/start",
        "from": {"id": user_id, "is_bot": False, "first_name": "Ян", "username": "yan"},
        "chat": {"id": user_id, "type": "private"},
    }
    return {
        "update_id": update_id if update_id is not None else message_id * 10 + 1,
        "message": msg,
    }


async def test_h2_start_single_message(tmp_path):
    """Один /start -> ровно одно отправленное сообщение (дубль приветствия)."""
    app, repo, clock, api = make_private_app(tmp_path)
    upd = private_start()
    await app.handle_update(upd)
    sent = api.messages(USER, "sendMessage")
    assert len(sent) == 1, f"welcome должен уйти ровно один раз, ушло {len(sent)}"
    assert "зарегистрирован" in sent[0].payload["text"]
    # ui_state указывает на это единственное сообщение
    st = repo.get_ui_state(USER)
    assert st["message_id"] == sent[0].result["message_id"]
    assert st["screen"] == {"s": "welcome"}
    # участник зарегистрирован
    assert repo.get_member(USER) is not None


async def test_h2_start_repeated_no_new_message(tmp_path):
    """Повторный /start не шлёт новое сообщение, а редактирует существующий экран."""
    app, repo, clock, api = make_private_app(tmp_path)
    await app.handle_update(private_start())
    first_mid = repo.get_ui_state(USER)["message_id"]

    upd2 = private_start(message_id=102, update_id=1021)
    await app.handle_update(upd2)
    sent = api.messages(USER, "sendMessage")
    assert len(sent) == 1, "повторный /start не должен создавать второе сообщение"
    edits = api.messages(USER, "editMessageText")
    assert edits, "повторный /start должен перерисовать существующий экран"
    assert repo.get_ui_state(USER)["message_id"] == first_mid
